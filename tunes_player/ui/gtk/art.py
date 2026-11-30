"""Load cover art into Gtk.Picture widgets from source-agnostic art_uri (#199).

Lookup order: memory cache, disk thumbnail, then the local art file or a
download. All file and network access happens on worker threads; the widget and
the memory cache are only touched on the GTK main loop.
"""

from __future__ import annotations

import enum
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from urllib.request import Request, urlopen

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

from tunes_player.core.art import find_cached_art_path, parse_art_uri
from tunes_player.core.art_queue import ByteLruCache, PriorityWorkQueue
from tunes_player.core.art_thumbnails import ThumbnailStore
from tunes_player.ui.gtk.release_grid import RELEASE_TILE_MAX_EDGE

FALLBACK_ICON = "audio-x-generic-symbolic"

ART_PRIORITY_VISIBLE = 0
ART_PRIORITY_PREFETCH = 1
# Checking that a cover already on screen is still current can wait.
_ART_PRIORITY_VERIFY = 2

# Covers up to this logical size share one decoded size and a disk thumbnail, so
# that resizing grid tiles never reloads them.
THUMBNAIL_ART_SIZE = RELEASE_TILE_MAX_EDGE
MEMORY_CACHE_MAX_BYTES = 128 * 1024 * 1024
# One per CPU core within these bounds: more shortens the wait for a new screenful,
# while the cap keeps the main loop from being crowded out.
_LOCAL_WORKERS = min(8, max(4, os.cpu_count() or 4))
_DOWNLOAD_WORKERS = 4
_DOWNLOAD_RETRY_DELAYS_MS = (2_000, 10_000)
_DOWNLOAD_TIMEOUT_SEC = 15
_JPEG_QUALITY = "90"

log = logging.getLogger(__name__)

_ArtKey = tuple[str, int]  # (art_uri, device pixels)


class _Status(enum.Enum):
    LOADED = enum.auto()
    UNCHANGED = enum.auto()
    NEEDS_DOWNLOAD = enum.auto()
    MISSING = enum.auto()
    FAILED = enum.auto()


@dataclass(frozen=True, slots=True)
class _CachedArt:
    texture: Gdk.Texture
    # Version of the local source file; empty for downloads.
    signature: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class _Result:
    status: _Status
    art: _CachedArt | None = None


@dataclass(slots=True)
class _Waiter:
    priority: int
    pixel_size: int
    fallback_icon: str
    on_done: Callable[[bool], None] | None


@dataclass(slots=True)
class _Request:
    """One load per key, shared by every widget that wants it."""

    key: _ArtKey
    thumbnail: bool
    known_signature: tuple[object, ...] | None = None
    download: bool = False
    retries: int = 0
    retry_source_id: int = 0
    waiters: dict[Gtk.Picture, _Waiter] = field(default_factory=dict)

    def priority(self) -> int:
        return min(
            (waiter.priority for waiter in self.waiters.values()),
            default=_ART_PRIORITY_VERIFY,
        )


def attach_art_picture(overlay: Gtk.Overlay, picture: Gtk.Picture) -> None:
    """Show *picture* in *overlay* without letting the cover size the widget.

    Covers are decoded larger than many tiles; as the main child, the picture
    would grow its tile to the image size.
    """
    overlay.set_child(Gtk.Box())
    overlay.add_overlay(picture)


class ArtLoader:
    """Resolve art_uri values into Gtk.Picture content. Use from the main loop."""

    def __init__(
        self,
        data_dir: Path,
        *,
        thumbnail_dir: Path | None = None,
        memory_max_bytes: int = MEMORY_CACHE_MAX_BYTES,
        retry_delays_ms: tuple[int, ...] = _DOWNLOAD_RETRY_DELAYS_MS,
    ) -> None:
        self._data_dir = data_dir
        self._thumbnails = None if thumbnail_dir is None else ThumbnailStore(thumbnail_dir)
        self._memory: ByteLruCache[_CachedArt] = ByteLruCache(memory_max_bytes)
        self._retry_delays_ms = retry_delays_ms
        self._requests: dict[_ArtKey, _Request] = {}
        self._picture_keys: dict[Gtk.Picture, _ArtKey] = {}
        # Downloads have their own workers so they never hold up cached covers.
        self._local_queue = PriorityWorkQueue(workers=_LOCAL_WORKERS, name="tunes-art")
        self._download_queue = PriorityWorkQueue(
            workers=_DOWNLOAD_WORKERS,
            name="tunes-art-download",
        )

    def set_picture(
        self,
        picture: Gtk.Picture,
        art_uri: str | None,
        *,
        pixel_size: int,
        priority: int = ART_PRIORITY_VISIBLE,
        fallback_icon: str = FALLBACK_ICON,
        on_done: Callable[[bool], None] | None = None,
    ) -> None:
        """Show *art_uri* in *picture*, replacing any earlier request for it.

        A cached cover is applied before this returns; otherwise the picture
        keeps its content until the load finishes. *on_done* receives False when
        the cover could not be loaded, and is not called after :meth:`cancel`.
        """
        self.cancel(picture)
        kind = parse_art_uri(art_uri)[0] if art_uri else None
        if kind not in ("local", "http"):
            self._show_fallback(picture, fallback_icon, pixel_size)
            if on_done is not None:
                on_done(True)
            return

        device_pixels = max(pixel_size, THUMBNAIL_ART_SIZE) * max(1, picture.get_scale_factor())
        key = (art_uri, device_pixels)
        cached = self._memory.get(key)
        if cached is not None:
            self._show_art(picture, art_uri, cached)
            if kind == "http":
                if on_done is not None:
                    on_done(True)
                return
            priority = _ART_PRIORITY_VERIFY

        waiter = _Waiter(priority, pixel_size, fallback_icon, on_done)
        self._picture_keys[picture] = key
        request = self._requests.get(key)
        if request is not None:
            request.waiters[picture] = waiter
            self._update_priority(request)
            return
        request = _Request(
            key,
            thumbnail=pixel_size <= THUMBNAIL_ART_SIZE,
            known_signature=None if cached is None else cached.signature,
        )
        request.waiters[picture] = waiter
        self._requests[key] = request
        self._submit(request)

    def set_priority(self, picture: Gtk.Picture, priority: int) -> None:
        """Change how urgently a pending cover is wanted."""
        key = self._picture_keys.get(picture)
        request = None if key is None else self._requests.get(key)
        if request is None:
            return
        waiter = request.waiters[picture]
        # A verification stays in the background: its cover is already visible.
        if waiter.priority != _ART_PRIORITY_VERIFY:
            waiter.priority = priority
            self._update_priority(request)

    def cancel(self, picture: Gtk.Picture) -> None:
        """Forget the pending request for *picture*."""
        key = self._picture_keys.pop(picture, None)
        request = None if key is None else self._requests.get(key)
        if request is None:
            return
        request.waiters.pop(picture, None)
        if request.waiters:
            self._update_priority(request)
        elif request.retry_source_id:
            GLib.source_remove(request.retry_source_id)
            del self._requests[request.key]
        elif self._queue(request).discard(request.key):
            del self._requests[request.key]
        # Otherwise it is running; the result is still worth caching.

    def close(self) -> None:
        self._local_queue.close()
        self._download_queue.close()

    def _queue(self, request: _Request) -> PriorityWorkQueue:
        return self._download_queue if request.download else self._local_queue

    def _update_priority(self, request: _Request) -> None:
        self._queue(request).set_priority(request.key, request.priority())

    def _submit(self, request: _Request) -> None:
        task = partial(
            self._run,
            request.key,
            thumbnail=request.thumbnail,
            download=request.download,
            known_signature=request.known_signature,
        )
        self._queue(request).put(request.key, task, priority=request.priority())

    # Worker threads

    def _run(
        self,
        key: _ArtKey,
        *,
        thumbnail: bool,
        download: bool,
        known_signature: tuple[object, ...] | None,
    ) -> None:
        art_uri, pixels = key
        try:
            kind, payload = parse_art_uri(art_uri)
            if kind == "local":
                result = self._load_local(art_uri, payload, pixels, thumbnail, known_signature)
            elif download:
                result = self._download(art_uri, pixels, thumbnail)
            else:
                result = self._load_downloaded(art_uri, pixels, thumbnail)
        except Exception:
            log.debug("Could not load cover art %s", art_uri, exc_info=True)
            result = _Result(_Status.FAILED)
        GLib.idle_add(self._finish, key, result)

    def _load_local(
        self,
        art_uri: str,
        album_id: str,
        pixels: int,
        thumbnail: bool,
        known_signature: tuple[object, ...] | None,
    ) -> _Result:
        path = find_cached_art_path(self._data_dir, album_id)
        if path is None:
            return _Result(_Status.MISSING)
        stat = path.stat()
        signature = (path.suffix, stat.st_mtime_ns, stat.st_size)
        if signature == known_signature:
            return _Result(_Status.UNCHANGED)
        store = self._thumbnails if thumbnail else None
        thumbnail_key = ThumbnailStore.key(art_uri, pixels, signature)
        if store is not None:
            art = self._read_thumbnail(store, thumbnail_key, pixels, signature)
            if art is not None:
                return _Result(_Status.LOADED, art)
        pixbuf = _decode_scaled(path.read_bytes(), pixels)
        if store is not None:
            _write_thumbnail(store, thumbnail_key, pixbuf)
        return _Result(_Status.LOADED, _CachedArt(_texture_from_pixbuf(pixbuf), signature))

    def _load_downloaded(self, url: str, pixels: int, thumbnail: bool) -> _Result:
        store = self._thumbnails if thumbnail else None
        if store is not None:
            art = self._read_thumbnail(store, ThumbnailStore.key(url, pixels), pixels, ())
            if art is not None:
                return _Result(_Status.LOADED, art)
        return _Result(_Status.NEEDS_DOWNLOAD)

    def _download(self, url: str, pixels: int, thumbnail: bool) -> _Result:
        request = Request(url, headers={"User-Agent": "Tunes/0.1"})
        with urlopen(request, timeout=_DOWNLOAD_TIMEOUT_SEC) as response:
            data = response.read()
        pixbuf = _decode_scaled(data, pixels)
        if thumbnail and self._thumbnails is not None:
            _write_thumbnail(self._thumbnails, ThumbnailStore.key(url, pixels), pixbuf)
        return _Result(_Status.LOADED, _CachedArt(_texture_from_pixbuf(pixbuf), ()))

    @staticmethod
    def _read_thumbnail(
        store: ThumbnailStore,
        thumbnail_key: str,
        pixels: int,
        signature: tuple[object, ...],
    ) -> _CachedArt | None:
        path = store.find(thumbnail_key)
        if path is None:
            return None
        try:
            pixbuf = _decode_scaled(path.read_bytes(), pixels)
        except (OSError, ValueError, GLib.Error):
            store.discard(path)
            return None
        return _CachedArt(_texture_from_pixbuf(pixbuf), signature)

    # Main loop

    def _finish(self, key: _ArtKey, result: _Result) -> bool:
        request = self._requests.get(key)
        if request is None:
            return False
        art_uri = key[0]
        if result.status is _Status.NEEDS_DOWNLOAD:
            if request.waiters:
                request.download = True
                self._submit(request)
            else:
                del self._requests[key]
        elif result.status is _Status.UNCHANGED:
            if self._memory.get(key) is not None or not request.waiters:
                self._complete(request, True)
            else:
                # Evicted while being verified, and someone still needs it.
                request.known_signature = None
                self._submit(request)
        elif result.art is not None:
            texture = result.art.texture
            size_bytes = texture.get_width() * texture.get_height() * 4
            self._memory.put(key, result.art, size_bytes)
            for picture in request.waiters:
                self._show_art(picture, art_uri, result.art)
            self._complete(request, True)
        else:
            self._fail(request, missing=result.status is _Status.MISSING)
        return False

    def _fail(self, request: _Request, *, missing: bool) -> None:
        art_uri = request.key[0]
        if missing:
            self._memory.discard(request.key)
        for picture, waiter in request.waiters.items():
            # A failed refresh keeps the cover; never keep another release's cover.
            if missing or getattr(picture, "_tunes_art_shown_uri", None) != art_uri:
                self._show_fallback(picture, waiter.fallback_icon, waiter.pixel_size)
        if request.download and request.waiters and request.retries < len(self._retry_delays_ms):
            delay = self._retry_delays_ms[request.retries]
            request.retries += 1
            request.retry_source_id = GLib.timeout_add(delay, self._retry, request)
            return
        self._complete(request, False)

    def _retry(self, request: _Request) -> bool:
        request.retry_source_id = 0
        self._submit(request)
        return False

    def _complete(self, request: _Request, loaded: bool) -> None:
        del self._requests[request.key]
        waiters = list(request.waiters.items())
        for picture, _waiter in waiters:
            self._picture_keys.pop(picture, None)
        for _picture, waiter in waiters:
            if waiter.on_done is not None:
                waiter.on_done(loaded)

    @staticmethod
    def _show_art(picture: Gtk.Picture, art_uri: str, art: _CachedArt) -> None:
        picture._tunes_art_shown_uri = art_uri
        picture.set_paintable(art.texture)

    @staticmethod
    def _show_fallback(picture: Gtk.Picture, icon_name: str, pixel_size: int) -> None:
        picture._tunes_art_shown_uri = None
        display = Gdk.Display.get_default()
        if display is None:
            picture.set_paintable(None)
            return
        picture.set_paintable(
            Gtk.IconTheme.get_for_display(display).lookup_icon(
                icon_name,
                None,
                pixel_size,
                max(1, picture.get_scale_factor()),
                Gtk.TextDirection.LTR,
                Gtk.IconLookupFlags.PRELOAD,
            )
        )


def _decode_scaled(data: bytes, pixels: int) -> GdkPixbuf.Pixbuf:
    """Decode *data* with its shorter side at most *pixels* (never upscaled)."""

    def on_size_prepared(loader: GdkPixbuf.PixbufLoader, width: int, height: int) -> None:
        scale = pixels / max(1, min(width, height))
        if scale < 1:
            loader.set_size(max(1, round(width * scale)), max(1, round(height * scale)))

    loader = GdkPixbuf.PixbufLoader()
    loader.connect("size-prepared", on_size_prepared)
    try:
        loader.write(data)
    finally:
        # Raises GLib.Error for truncated or unrecognized data.
        loader.close()
    pixbuf = loader.get_pixbuf()
    if pixbuf is None:
        raise ValueError("No image in cover art data")
    return pixbuf


def _texture_from_pixbuf(pixbuf: GdkPixbuf.Pixbuf) -> Gdk.Texture:
    """Immutable texture, safe to create on a worker thread."""
    return Gdk.MemoryTexture.new(
        pixbuf.get_width(),
        pixbuf.get_height(),
        Gdk.MemoryFormat.R8G8B8A8 if pixbuf.get_has_alpha() else Gdk.MemoryFormat.R8G8B8,
        pixbuf.read_pixel_bytes(),
        pixbuf.get_rowstride(),
    )


def _write_thumbnail(store: ThumbnailStore, key: str, pixbuf: GdkPixbuf.Pixbuf) -> None:
    """Cache *pixbuf*; failing to do so must not fail the load."""
    try:
        if pixbuf.get_has_alpha():
            saved, data = pixbuf.save_to_bufferv("png", [], [])
            suffix = ".png"
        else:
            saved, data = pixbuf.save_to_bufferv("jpeg", ["quality"], [_JPEG_QUALITY])
            suffix = ".jpg"
    except GLib.Error:
        log.debug("Could not encode cover thumbnail", exc_info=True)
        return
    if saved:
        store.write(key, data, suffix)
