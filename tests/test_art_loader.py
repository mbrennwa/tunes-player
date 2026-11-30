"""Tests for the GTK cover art loader (#199)."""

from __future__ import annotations

import io
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

from tunes_player.core.art import art_cache_path, local_art_uri
from tunes_player.ui.gtk import art as art_module
from tunes_player.ui.gtk.art import ArtLoader, attach_art_picture

_ALBUM = "local:album:1"
_URI = local_art_uri(_ALBUM)
_URL = "https://example.invalid/cover.jpg"


def _png(width: int = 600, height: int = 600, *, color: int = 0xFF0000FF, alpha: bool = False) -> bytes:
    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, alpha, 8, width, height)
    pixbuf.fill(color)
    _saved, data = pixbuf.save_to_bufferv("png", [], [])
    return data


class _Downloads:
    """Stand-in for ``urlopen``: fails *failures* times, then serves *data*."""

    def __init__(self, data: bytes, *, failures: int = 0) -> None:
        self.data = data
        self.failures = failures
        self.calls = 0
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self, _request: object, timeout: float) -> io.BytesIO:
        self.calls += 1
        self.gate.wait(5)
        if self.calls <= self.failures:
            raise OSError("offline")
        return io.BytesIO(self.data)


class ArtLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name) / "data"
        self.thumbnail_dir = Path(tmp.name) / "thumbs"
        self.loader = self._loader()
        self.results: list[bool] = []
        self.decodes = 0
        decode = art_module._decode_scaled

        def counting_decode(data: bytes, pixels: int) -> GdkPixbuf.Pixbuf:
            self.decodes += 1
            return decode(data, pixels)

        patcher = patch.object(art_module, "_decode_scaled", counting_decode)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _loader(self, **kwargs: object) -> ArtLoader:
        loader = ArtLoader(
            self.data_dir,
            thumbnail_dir=self.thumbnail_dir,
            retry_delays_ms=(1, 1),
            **kwargs,
        )
        self.addCleanup(loader.close)
        return loader

    def _write_local(self, data: bytes) -> Path:
        path = art_cache_path(self.data_dir, _ALBUM, "image/png")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def _wait(self, condition: Callable[[], bool]) -> None:
        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            if not context.iteration(False):
                time.sleep(0.001)

    def _load(
        self,
        picture: Gtk.Picture,
        uri: str | None = _URI,
        *,
        loader: ArtLoader | None = None,
        pixel_size: int = 200,
    ) -> bool:
        before = len(self.results)
        (loader or self.loader).set_picture(
            picture,
            uri,
            pixel_size=pixel_size,
            on_done=self.results.append,
        )
        self._wait(lambda: len(self.results) > before)
        return self.results[-1]

    def test_decodes_shorter_side_to_tile_size_and_writes_thumbnail(self) -> None:
        self._write_local(_png(900, 600))
        picture = Gtk.Picture()

        self.assertTrue(self._load(picture))

        texture = picture.get_paintable()
        self.assertIsInstance(texture, Gdk.Texture)
        self.assertEqual((texture.get_width(), texture.get_height()), (300, 200))
        self.assertEqual([p.suffix for p in self.thumbnail_dir.iterdir()], [".jpg"])

    def test_texture_keeps_the_colors(self) -> None:
        # An odd width gives opaque pixbufs padded rows.
        for alpha, color in ((False, 0x204080FF), (True, 0x20408080)):
            self._write_local(_png(101, 101, color=color, alpha=alpha))
            picture = Gtk.Picture()
            self._load(picture, loader=ArtLoader(self.data_dir))

            loader = GdkPixbuf.PixbufLoader()
            loader.write(picture.get_paintable().save_to_png_bytes().get_data())
            loader.close()
            shown = loader.get_pixbuf()
            offset = 50 * shown.get_rowstride() + 100 * shown.get_n_channels()
            pixel = shown.get_pixels()[offset : offset + (4 if alpha else 3)]
            self.assertEqual(pixel, color.to_bytes(4, "big")[: len(pixel)])

    def test_small_cover_is_not_upscaled(self) -> None:
        self._write_local(_png(80, 80))
        picture = Gtk.Picture()

        self._load(picture)

        self.assertEqual(picture.get_paintable().get_width(), 80)

    def test_transparent_cover_keeps_png_thumbnail(self) -> None:
        self._write_local(_png(alpha=True, color=0xFF000080))

        self._load(Gtk.Picture())

        self.assertEqual([p.suffix for p in self.thumbnail_dir.iterdir()], [".png"])

    def test_cached_cover_is_shown_immediately_and_not_decoded_again(self) -> None:
        self._write_local(_png())
        first = Gtk.Picture()
        self._load(first)
        second = Gtk.Picture()

        self.loader.set_picture(second, _URI, pixel_size=48, on_done=self.results.append)

        self.assertIs(second.get_paintable(), first.get_paintable())
        self._wait(lambda: len(self.results) == 2)
        self.assertEqual(self.results, [True, True])
        self.assertEqual(self.decodes, 1)

    def test_changed_local_file_replaces_cached_cover(self) -> None:
        self._write_local(_png(600, 600))
        picture = Gtk.Picture()
        self._load(picture)
        old = picture.get_paintable()

        self._write_local(_png(300, 600, color=0x00FF00FF))
        self.assertTrue(self._load(picture))

        self.assertIsNot(picture.get_paintable(), old)
        self.assertEqual(picture.get_paintable().get_height(), 400)

    def test_failed_refresh_keeps_the_cover(self) -> None:
        path = self._write_local(_png())
        picture = Gtk.Picture()
        self._load(picture)
        old = picture.get_paintable()
        path.write_bytes(_png()[:40])

        self.assertFalse(self._load(picture))

        self.assertIs(picture.get_paintable(), old)

    def test_removed_local_file_shows_fallback(self) -> None:
        path = self._write_local(_png())
        picture = Gtk.Picture()
        self._load(picture)
        path.unlink()

        self.assertFalse(self._load(picture))

        self.assertNotIsInstance(picture.get_paintable(), Gdk.Texture)

    def test_broken_file_loads_after_repair(self) -> None:
        self._write_local(_png()[:40])
        picture = Gtk.Picture()
        self.assertFalse(self._load(picture))

        self._write_local(_png())

        self.assertTrue(self._load(picture))
        self.assertIsInstance(picture.get_paintable(), Gdk.Texture)

    def test_failed_load_does_not_keep_another_cover(self) -> None:
        self._write_local(_png())
        picture = Gtk.Picture()
        self._load(picture)

        self.assertFalse(self._load(picture, local_art_uri("local:album:none")))

        self.assertNotIsInstance(picture.get_paintable(), Gdk.Texture)

    def test_thumbnail_is_used_after_restart(self) -> None:
        self._write_local(_png())
        self._load(Gtk.Picture())
        picture = Gtk.Picture()

        with patch.object(art_module, "_write_thumbnail") as write:
            self.assertTrue(self._load(picture, loader=self._loader()))

        write.assert_not_called()
        self.assertEqual(picture.get_paintable().get_width(), 200)

    def test_damaged_thumbnail_is_recreated(self) -> None:
        self._write_local(_png())
        self._load(Gtk.Picture())
        (thumbnail,) = self.thumbnail_dir.iterdir()
        thumbnail.write_bytes(b"not an image")
        picture = Gtk.Picture()

        self.assertTrue(self._load(picture, loader=self._loader()))

        self.assertIsInstance(picture.get_paintable(), Gdk.Texture)
        self.assertGreater(thumbnail.stat().st_size, len(b"not an image"))

    def test_large_cover_is_not_written_as_thumbnail(self) -> None:
        self._write_local(_png(900, 900))
        picture = Gtk.Picture()

        self._load(picture, pixel_size=320)

        self.assertEqual(picture.get_paintable().get_width(), 320)
        self.assertFalse(self.thumbnail_dir.exists())

    def test_download_is_retried(self) -> None:
        downloads = _Downloads(_png(), failures=2)
        picture = Gtk.Picture()

        with patch.object(art_module, "urlopen", downloads):
            self.assertTrue(self._load(picture, _URL))

        self.assertEqual(downloads.calls, 3)
        self.assertIsInstance(picture.get_paintable(), Gdk.Texture)

    def test_download_gives_up_and_can_be_requested_again(self) -> None:
        downloads = _Downloads(_png(), failures=3)
        picture = Gtk.Picture()

        with patch.object(art_module, "urlopen", downloads):
            self.assertFalse(self._load(picture, _URL))
            self.assertEqual(downloads.calls, 3)
            self.assertTrue(self._load(picture, _URL))

    def test_downloaded_cover_is_not_downloaded_after_restart(self) -> None:
        downloads = _Downloads(_png())

        with patch.object(art_module, "urlopen", downloads):
            self._load(Gtk.Picture(), _URL)
            self.assertTrue(self._load(Gtk.Picture(), _URL, loader=self._loader()))

        self.assertEqual(downloads.calls, 1)

    def test_simultaneous_requests_share_one_download(self) -> None:
        downloads = _Downloads(_png())
        downloads.gate.clear()
        pictures = [Gtk.Picture(), Gtk.Picture()]

        with patch.object(art_module, "urlopen", downloads):
            for picture in pictures:
                self.loader.set_picture(picture, _URL, pixel_size=200, on_done=self.results.append)
            self._wait(lambda: downloads.calls == 1)
            downloads.gate.set()
            self._wait(lambda: len(self.results) == 2)

        self.assertEqual(downloads.calls, 1)
        self.assertIs(pictures[0].get_paintable(), pictures[1].get_paintable())

    def test_cancelled_request_is_not_reported_but_still_cached(self) -> None:
        downloads = _Downloads(_png())
        downloads.gate.clear()
        picture = Gtk.Picture()

        with patch.object(art_module, "urlopen", downloads):
            self.loader.set_picture(picture, _URL, pixel_size=200, on_done=self.results.append)
            self._wait(lambda: downloads.calls == 1)
            self.loader.cancel(picture)
            downloads.gate.set()
            self._wait(lambda: not self.loader._requests)

        self.assertEqual(self.results, [])
        self.assertIsNone(picture.get_paintable())
        later = Gtk.Picture()
        self.loader.set_picture(later, _URL, pixel_size=200)
        self.assertIsInstance(later.get_paintable(), Gdk.Texture)

    def test_cancel_stops_pending_retries(self) -> None:
        downloads = _Downloads(_png(), failures=99)
        loader = ArtLoader(self.data_dir, retry_delays_ms=(60_000,))
        self.addCleanup(loader.close)
        picture = Gtk.Picture()

        with patch.object(art_module, "urlopen", downloads):
            loader.set_picture(picture, _URL, pixel_size=200)
            self._wait(lambda: any(r.retry_source_id for r in loader._requests.values()))
            loader.cancel(picture)

        self.assertEqual(loader._requests, {})

    def test_missing_uri_shows_fallback_at_once(self) -> None:
        picture = Gtk.Picture()

        self.loader.set_picture(picture, None, pixel_size=200, on_done=self.results.append)

        self.assertEqual(self.results, [True])


class AttachArtPictureTests(unittest.TestCase):
    def test_cover_does_not_size_the_widget(self) -> None:
        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 400, 400)
        picture = Gtk.Picture()
        picture.set_paintable(art_module._texture_from_pixbuf(pixbuf))
        overlay = Gtk.Overlay()
        attach_art_picture(overlay, picture)
        overlay.set_size_request(150, 150)

        for orientation in (Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL):
            _minimum, natural, _min_baseline, _nat_baseline = overlay.measure(orientation, -1)
            self.assertEqual(natural, 150)


if __name__ == "__main__":
    unittest.main()
