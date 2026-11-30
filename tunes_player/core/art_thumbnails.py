"""Size-limited on-disk store of pre-scaled cover art (#199).

Everything in the store can be recreated from the local art cache or by
downloading, so it lives in the cache directory and may be deleted at any time.
Entries are never invalidated explicitly: a changed source gets a new key, and
the size limit reclaims entries that are no longer used.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from pathlib import Path

from tunes_player.core.atomic_write import atomic_write_bytes

THUMBNAIL_CACHE_MAX_BYTES = 200 * 1024 * 1024
# Pruning goes below the limit so that it does not run again on the next write.
_PRUNE_TARGET_RATIO = 0.9
_ABANDONED_TEMP_AGE_SEC = 3600.0
_SUFFIXES = (".jpg", ".png")
_ENTRY_NAME = re.compile(r"[0-9a-f]{32}\.(jpg|png)")
_TEMP_NAME = re.compile(r"\.[0-9a-f]{32}\.(jpg|png)\.\d+\.\d+\.tmp")

log = logging.getLogger(__name__)


class ThumbnailStore:
    """Thread-safe thumbnail files, evicting the least recently used."""

    def __init__(
        self,
        directory: Path,
        *,
        max_bytes: int = THUMBNAIL_CACHE_MAX_BYTES,
    ) -> None:
        self._directory = directory
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        # Unknown until the first write scans the directory.
        self._total_bytes: int | None = None

    @staticmethod
    def key(art_uri: str, pixel_size: int, signature: tuple[object, ...] = ()) -> str:
        """Entry key; *signature* identifies the version of a changeable source."""
        raw = "\0".join([art_uri, str(pixel_size), *(str(part) for part in signature)])
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def find(self, key: str) -> Path | None:
        """Return the entry for *key* and mark it as recently used."""
        for suffix in _SUFFIXES:
            path = self._directory / f"{key}{suffix}"
            try:
                os.utime(path)
            except FileNotFoundError:
                continue
            except OSError:
                if not path.is_file():
                    continue
            return path
        return None

    def write(self, key: str, data: bytes, suffix: str) -> Path | None:
        """Store *data*; return None when the cache cannot be written."""
        path = self._directory / f"{key}{suffix}"
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, data)
        except OSError:
            log.debug("Could not write cover thumbnail %s", path, exc_info=True)
            return None
        with self._lock:
            if self._total_bytes is None:
                self._total_bytes = sum(size for _mtime, size, _path in self._scan())
            else:
                self._total_bytes += len(data)
            if self._total_bytes > self._max_bytes:
                self._prune_locked()
        return path

    def discard(self, path: Path) -> None:
        """Remove a damaged entry."""
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove cover thumbnail %s", path, exc_info=True)

    def _scan(self) -> list[tuple[float, int, Path]]:
        """``(mtime, size, path)`` per entry; also drops abandoned temporary files."""
        entries: list[tuple[float, int, Path]] = []
        now = time.time()
        try:
            children = list(self._directory.iterdir())
        except OSError:
            return entries
        for path in children:
            is_entry = _ENTRY_NAME.fullmatch(path.name) is not None
            if not is_entry and _TEMP_NAME.fullmatch(path.name) is None:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if is_entry:
                entries.append((stat.st_mtime, stat.st_size, path))
            elif now - stat.st_mtime > _ABANDONED_TEMP_AGE_SEC:
                self.discard(path)
        return entries

    def _prune_locked(self) -> None:
        entries = sorted(self._scan())
        total = sum(size for _mtime, size, _path in entries)
        target = int(self._max_bytes * _PRUNE_TARGET_RATIO)
        for _mtime, size, path in entries:
            if total <= target:
                break
            self.discard(path)
            total -= size
        self._total_bytes = total
