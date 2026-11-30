"""Volume of a network MPD output (#190).

One :class:`RemoteMpdVolume` per selected output. It keeps its own MPD
connection, separate from playback, so the level is known before a track is
loaded. MPD's ``status.volume`` is the truth: Tunes only writes a level the
user chose, and never one on connect, reconnect or output switch.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence

from tunes_player.core.playback.mpd_client import (
    MpdCommandError,
    MpdError,
    MpdIdleConnection,
    parse_status_volume,
)

log = logging.getLogger(__name__)

VolumeUpdate = Callable[[bool, float | None, int], None]
ConnectionFactory = Callable[[str, int], MpdIdleConnection]

# "player": a PulseAudio mixer in MPD only reports a volume while its output is open.
_IDLE_SUBSYSTEMS = ("mixer", "output", "player")
LIVENESS_SEC = 30.0
MIN_WRITE_INTERVAL_SEC = 0.05
RETRY_DELAYS_SEC = (1.0, 2.0, 5.0, 10.0)


class RemoteMpdVolume:
    """Read and set one MPD server's volume from a background thread.

    ``on_update(available, level, revision)`` is called from that thread when
    the level or availability changes for a reason other than Tunes' own write.
    No level change is reported while a write is pending or the slider is held;
    the level is reported again after the drag. A listener that handles the
    update later must ignore its level unless :meth:`is_current` still holds.
    The setters never block on the network.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        on_update: VolumeUpdate,
        connection_factory: ConnectionFactory | None = None,
        liveness_sec: float = LIVENESS_SEC,
        min_write_interval_sec: float = MIN_WRITE_INTERVAL_SEC,
        retry_delays_sec: Sequence[float] = RETRY_DELAYS_SEC,
    ) -> None:
        self.host = host
        self.port = port
        self._on_update = on_update
        self._factory = connection_factory or (lambda h, p: MpdIdleConnection(h, p))
        self._liveness_sec = liveness_sec
        self._min_write_interval_sec = min_write_interval_sec
        self._retry_delays_sec = tuple(retry_delays_sec) or (1.0,)
        self._lock = threading.Lock()
        self._target: int | None = None
        self._gesture = False
        self._resync = False
        self._revision = 0  # advances when the user takes over the level
        self._closed = threading.Event()
        self._conn: MpdIdleConnection | None = None
        # Worker thread only:
        self._failures = 0
        self._available: bool | None = None
        self._reported: int | None = None  # level the listener believes
        self._device: int | None = None  # last level read from or written to MPD
        self._last_write_at = 0.0
        self._thread = threading.Thread(
            target=self._run, name="tunes-mpd-volume", daemon=True
        )

    # -- caller side ---------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def set_target(self, level: float) -> None:
        value = max(0, min(100, int(round(level * 100))))
        with self._lock:
            self._target = value
            self._revision += 1
        self._wake()

    def begin_gesture(self) -> None:
        with self._lock:
            self._gesture = True
            self._resync = False  # end_gesture asks again
            self._revision += 1

    def end_gesture(self) -> None:
        with self._lock:
            self._gesture = False
            self._resync = True
        self._wake()

    def is_current(self, revision: int) -> bool:
        """False once the user set or grabbed the level after that update."""
        with self._lock:
            return revision == self._revision

    def close(self, *, wait: float = 0.0) -> None:
        """Stop the worker; optionally wait up to ``wait`` seconds for it."""
        self._closed.set()
        conn = self._conn
        if conn is not None:
            conn.close()
        if (
            wait > 0
            and self._thread.is_alive()
            and self._thread is not threading.current_thread()
        ):
            self._thread.join(wait)

    def _wake(self) -> None:
        conn = self._conn
        if conn is not None:
            conn.wake()

    # -- worker --------------------------------------------------------

    def _run(self) -> None:
        while not self._closed.is_set():
            conn = self._factory(self.host, self.port)
            self._conn = conn
            if self._closed.is_set():
                conn.close()
            try:
                conn.connect()
                self._session(conn)
            except (MpdError, OSError) as exc:
                log.debug("MPD volume connection to %s:%s: %s", self.host, self.port, exc)
            finally:
                self._conn = None
                conn.release()
            if self._closed.is_set():
                return
            # Never replay a level after a reconnect.
            with self._lock:
                self._target = None
                self._resync = False
                revision = self._revision
            self._device = None
            if self._available is not False:
                self._publish(False, None, revision)
            delays = self._retry_delays_sec
            self._closed.wait(delays[min(self._failures, len(delays) - 1)])
            self._failures += 1

    def _session(self, conn: MpdIdleConnection) -> None:
        # Writes are accepted only after a fresh status from this connection.
        with self._lock:
            self._target = None
            self._resync = False
        self._read(conn)
        self._failures = 0  # only a server that answers status resets the backoff
        while not self._closed.is_set():
            with self._lock:
                busy = self._target is not None or self._resync
            if not busy:
                conn.idle(_IDLE_SUBSYSTEMS, timeout=self._liveness_sec)
            self._write_pending(conn)
            self._read(conn)

    def _write_pending(self, conn: MpdIdleConnection) -> None:
        with self._lock:
            if self._target is None:
                return
        wait = self._last_write_at + self._min_write_interval_sec - time.monotonic()
        if wait > 0 and self._closed.wait(wait):
            return
        with self._lock:
            target, self._target = self._target, None
        if target is None:
            return
        if target == self._device:
            self._reported = target
            return
        try:
            conn.command("setvol", target)
        except MpdCommandError as exc:
            log.info("MPD %s:%s refused setvol %s: %s", self.host, self.port, target, exc)
            # The listener shows a level MPD did not take; report the real one.
            self._reported = None
            return
        self._last_write_at = time.monotonic()
        self._device = target
        self._reported = target

    def _read(self, conn: MpdIdleConnection) -> None:
        level = parse_status_volume(conn.command_dict("status"))
        self._device = level
        with self._lock:
            pending = self._target is not None or self._gesture
            # The listener may have dropped an update the drag made stale.
            after_drag = self._resync and not pending
            if not pending:
                self._resync = False
            revision = self._revision
        available = level is not None
        if available != self._available:
            self._publish(available, level, revision)
        elif available and not pending and (after_drag or level != self._reported):
            self._publish(True, level, revision)

    def _publish(self, available: bool, level: int | None, revision: int) -> None:
        self._available = available
        self._reported = level
        try:
            self._on_update(
                available, None if level is None else level / 100, revision
            )
        except Exception:
            log.exception("MPD volume listener failed")
