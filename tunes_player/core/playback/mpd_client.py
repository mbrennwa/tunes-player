"""Minimal MPD protocol client (#60).

MPD speaks a line-based text protocol over TCP: the server greets with
``OK MPD <version>``, each command is one line, and a reply is zero or more
``key: value`` lines terminated by ``OK`` or ``ACK [code@index] {command} message``.
Only the commands Tunes needs are wrapped here.
"""

from __future__ import annotations

import os
import re
import select
import socket
import threading
import time
from collections.abc import Iterable, Sequence

DEFAULT_TIMEOUT_SEC = 5.0
# Connecting to a dead host should fail fast: engine creation can run on the UI thread.
CONNECT_TIMEOUT_SEC = 3.0

_ACK = re.compile(r"^ACK \[(?P<code>\d+)@(?P<index>\d+)\] \{(?P<command>[^}]*)\} (?P<message>.*)$")


class MpdError(Exception):
    """Base class for MPD client errors."""


class MpdConnectionError(MpdError, OSError):
    """The server could not be reached or the connection broke."""


class MpdCommandError(MpdError):
    """MPD answered with ``ACK``."""

    def __init__(self, code: int, command: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.command = command
        self.message = message


def quote_argument(value: object) -> str:
    """Quote one command argument for the MPD protocol."""
    text = str(value)
    if "\n" in text or "\r" in text:
        raise ValueError("MPD arguments must not contain line breaks")
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def format_command(name: str, *args: object) -> str:
    return " ".join([name, *(quote_argument(arg) for arg in args)])


def _reply_line(text: str, pairs: list[tuple[str, str]], command: str) -> bool:
    """Add one reply line to ``pairs``; True at the closing ``OK``."""
    if text == "OK":
        return True
    if text.startswith("ACK"):
        match = _ACK.match(text)
        if match is None:
            raise MpdCommandError(0, command, text)
        raise MpdCommandError(int(match["code"]), match["command"], match["message"])
    key, sep, value = text.partition(": ")
    if not sep:
        key, _, value = text.partition(":")
    pairs.append((key.strip().casefold(), value))
    return False


class MpdClient:
    """One blocking MPD connection; calls are serialized with a lock."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.host = host
        self.port = port
        self._timeout = timeout
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._reader = None
        self.protocol_version: str | None = None

    # -- connection ----------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        with self._lock:
            self.close()
            try:
                sock = socket.create_connection(
                    (self.host, self.port),
                    timeout=min(self._timeout, CONNECT_TIMEOUT_SEC),
                )
            except OSError as exc:
                raise MpdConnectionError(
                    f"Could not connect to MPD at {self.host}:{self.port}: {exc}"
                ) from exc
            sock.settimeout(self._timeout)
            self._sock = sock
            self._reader = sock.makefile("rb")
            try:
                greeting = self._readline()
            except MpdConnectionError:
                self.close()
                raise
            if not greeting.startswith("OK MPD"):
                self.close()
                raise MpdConnectionError(
                    f"{self.host}:{self.port} is not an MPD server (greeting: {greeting!r})"
                )
            self.protocol_version = greeting.split(" ", 2)[2] if greeting.count(" ") >= 2 else None

    def close(self) -> None:
        with self._lock:
            reader, sock = self._reader, self._sock
            self._reader = None
            self._sock = None
            for item in (reader, sock):
                if item is None:
                    continue
                try:
                    item.close()
                except OSError:
                    pass

    # -- protocol ------------------------------------------------------

    def _readline(self) -> str:
        reader = self._reader
        if reader is None:
            raise MpdConnectionError("Not connected to MPD")
        try:
            raw = reader.readline()
        except (OSError, ValueError) as exc:
            self.close()
            raise MpdConnectionError(f"MPD connection error: {exc}") from exc
        if not raw:
            self.close()
            raise MpdConnectionError("MPD closed the connection")
        return raw.decode("utf-8", errors="replace").rstrip("\n")

    def _send_and_read(self, line: str) -> list[tuple[str, str]]:
        sock = self._sock
        if sock is None:
            raise MpdConnectionError("Not connected to MPD")
        try:
            sock.sendall(line.encode("utf-8") + b"\n")
        except OSError as exc:
            self.close()
            raise MpdConnectionError(f"MPD connection error: {exc}") from exc
        pairs: list[tuple[str, str]] = []
        command = line.split(" ", 1)[0]
        while not _reply_line(self._readline(), pairs, command):
            pass
        return pairs

    def command(self, name: str, *args: object) -> list[tuple[str, str]]:
        """Run one command; reconnect once if the connection was dropped."""
        line = format_command(name, *args)
        with self._lock:
            if self._sock is None:
                self.connect()
            try:
                return self._send_and_read(line)
            except MpdConnectionError:
                self.connect()
                return self._send_and_read(line)

    def command_dict(self, name: str, *args: object) -> dict[str, str]:
        result: dict[str, str] = {}
        for key, value in self.command(name, *args):
            result[key] = value
        return result

    # -- commands Tunes uses -------------------------------------------

    def ping(self) -> None:
        self.command("ping")

    def status(self) -> dict[str, str]:
        return self.command_dict("status")

    def currentsong(self) -> dict[str, str]:
        return self.command_dict("currentsong")

    def clear(self) -> None:
        self.command("clear")

    def add(self, uri: str) -> None:
        self.command("add", uri)

    def play(self, position: int = 0) -> None:
        self.command("play", position)

    def pause(self, paused: bool) -> None:
        self.command("pause", 1 if paused else 0)

    def stop(self) -> None:
        self.command("stop")

    def seekcur(self, position_sec: float) -> None:
        self.command("seekcur", f"{max(0.0, position_sec):.3f}")

    def command_list(self, commands: Iterable[tuple[str, tuple[object, ...]]]) -> None:
        """Run several commands atomically (``command_list_begin`` block)."""
        lines = ["command_list_begin"]
        lines.extend(format_command(name, *args) for name, args in commands)
        lines.append("command_list_end")
        block = "\n".join(lines)
        with self._lock:
            if self._sock is None:
                self.connect()
            try:
                self._send_and_read(block)
            except MpdConnectionError:
                self.connect()
                self._send_and_read(block)


def parse_status_time(status: dict[str, str]) -> tuple[float, float | None]:
    """Return ``(elapsed_sec, duration_sec)`` from an MPD ``status`` reply."""
    elapsed = _float_or_none(status.get("elapsed"))
    duration = _float_or_none(status.get("duration"))
    if elapsed is None or duration is None:
        time_field = status.get("time", "")
        left, sep, right = time_field.partition(":")
        if sep:
            if elapsed is None:
                elapsed = _float_or_none(left)
            if duration is None:
                duration = _float_or_none(right)
    if duration is not None and duration <= 0:
        duration = None
    return (elapsed if elapsed is not None else 0.0), duration


def parse_status_volume(status: dict[str, str]) -> int | None:
    """MPD volume 0–100, or None when the server reports no mixer."""
    try:
        volume = int(status.get("volume", ""))
    except ValueError:
        return None
    return volume if 0 <= volume <= 100 else None


def _float_or_none(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def probe_mpd(
    host: str, port: int, *, timeout: float = CONNECT_TIMEOUT_SEC
) -> tuple[str, bool]:
    """Return the protocol version and whether the server offers volume control.

    Raises :class:`MpdError` when the server is unreachable or not MPD.
    """
    client = MpdClient(host, port, timeout=timeout)
    try:
        client.connect()
        volume = parse_status_volume(client.status())
        return client.protocol_version or "unknown", volume is not None
    finally:
        client.close()


class MpdIdleConnection:
    """One MPD connection for a worker that waits in ``idle`` (#190).

    Unlike :class:`MpdClient` it never resends a command after a connection
    error, :meth:`wake` interrupts a wait, and :meth:`close` works from any
    thread without waiting for a blocked read. Only one thread uses it.
    """

    def __init__(
        self, host: str, port: int, *, timeout: float = DEFAULT_TIMEOUT_SEC
    ) -> None:
        self.host = host
        self.port = port
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._buffer = bytearray()
        self._closed = False
        self._fd_lock = threading.Lock()
        self._released = False
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self.protocol_version: str | None = None

    def connect(self) -> None:
        if self._closed:
            raise MpdConnectionError("Connection closed")
        try:
            sock = socket.create_connection(
                (self.host, self.port),
                timeout=min(self._timeout, CONNECT_TIMEOUT_SEC),
            )
        except OSError as exc:
            raise MpdConnectionError(
                f"Could not connect to MPD at {self.host}:{self.port}: {exc}"
            ) from exc
        self._sock = sock
        if self._closed:
            self._shutdown()
        greeting = self._readline(self._deadline())
        if not greeting.startswith("OK MPD"):
            raise MpdConnectionError(
                f"{self.host}:{self.port} is not an MPD server (greeting: {greeting!r})"
            )
        parts = greeting.split(" ", 2)
        self.protocol_version = parts[2] if len(parts) > 2 else None

    def command(self, name: str, *args: object) -> list[tuple[str, str]]:
        """Run one command. A connection error is raised, never retried."""
        self._send(format_command(name, *args))
        return self._read_reply(name, self._deadline())

    def command_dict(self, name: str, *args: object) -> dict[str, str]:
        return dict(self.command(name, *args))

    def idle(self, subsystems: Sequence[str], *, timeout: float) -> list[str]:
        """Wait for a change, :meth:`wake` or ``timeout``; return changed subsystems."""
        self._send(format_command("idle", *subsystems))
        sock = self._require_socket()
        if b"\n" in self._buffer:
            interrupted = False
        else:
            try:
                ready, _, _ = select.select(
                    [sock, self._wake_r], [], [], max(0.0, timeout)
                )
            except (OSError, ValueError) as exc:
                raise MpdConnectionError(f"MPD connection error: {exc}") from exc
            interrupted = sock not in ready
        self._drain_wake()
        if self._closed:
            raise MpdConnectionError("Connection closed")
        if interrupted:
            # MPD ignores noidle when it has already answered, so exactly one
            # reply follows either way.
            self._send("noidle")
        pairs = self._read_reply("idle", self._deadline())
        return [value for key, value in pairs if key == "changed"]

    def wake(self) -> None:
        """Interrupt a running or the next :meth:`idle`."""
        with self._fd_lock:
            if self._released:
                return
            try:
                os.write(self._wake_w, b"\0")
            except OSError:
                pass

    def close(self) -> None:
        """Abort from any thread; the owning thread then gets a connection error."""
        self._closed = True
        self._shutdown()
        self.wake()

    def release(self) -> None:
        """Free the socket and wake pipe (owning thread, after use)."""
        self._closed = True
        with self._fd_lock:
            if self._released:
                return
            self._released = True
            for fd in (self._wake_r, self._wake_w):
                try:
                    os.close(fd)
                except OSError:
                    pass
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    # -- internals -----------------------------------------------------

    def _deadline(self) -> float:
        return time.monotonic() + self._timeout

    def _require_socket(self) -> socket.socket:
        sock = self._sock
        if sock is None or self._closed:
            raise MpdConnectionError("Not connected to MPD")
        return sock

    def _shutdown(self) -> None:
        sock = self._sock
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _drain_wake(self) -> None:
        with self._fd_lock:
            if self._released:
                return
            try:
                while os.read(self._wake_r, 64):
                    pass
            except OSError:
                pass

    def _send(self, line: str) -> None:
        sock = self._require_socket()
        try:
            sock.sendall(line.encode("utf-8") + b"\n")
        except OSError as exc:
            raise MpdConnectionError(f"MPD connection error: {exc}") from exc

    def _readline(self, deadline: float) -> str:
        while True:
            index = self._buffer.find(b"\n")
            if index >= 0:
                raw = bytes(self._buffer[:index])
                del self._buffer[: index + 1]
                return raw.decode("utf-8", errors="replace")
            sock = self._require_socket()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MpdConnectionError("MPD did not answer in time")
            try:
                ready, _, _ = select.select([sock], [], [], remaining)
                if not ready:
                    continue
                chunk = sock.recv(65536)
            except (OSError, ValueError) as exc:
                raise MpdConnectionError(f"MPD connection error: {exc}") from exc
            if not chunk:
                raise MpdConnectionError("MPD closed the connection")
            self._buffer.extend(chunk)

    def _read_reply(self, command: str, deadline: float) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        while not _reply_line(self._readline(deadline), pairs, command):
            pass
        return pairs
