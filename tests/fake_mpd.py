"""In-process fake MPD server for tests (#60).

Implements just enough of the MPD line protocol for ``MpdClient`` / ``MpdEngine``:
``ping``, ``status``, ``currentsong``, ``clear``, ``add``, ``play``, ``pause``,
``stop``, ``seek``, ``seekcur``, ``clearerror``, ``setvol``, ``idle``/``noidle``
and ``command_list_begin`` blocks.

Tests drive the "player" directly: set :attr:`elapsed`, call :meth:`finish_track`
for a natural end of track, or set :attr:`busy` to make opening the output fail
the way a single-owner ALSA device does (MPD stays in ``pause`` with ``error``).
:attr:`volume` is None for a server without a mixer; :meth:`set_volume` changes
it the way another client would. Like MPD, every change is queued for every
connected client and delivered on its next ``idle``.
"""

from __future__ import annotations

import select
import socket
import socketserver
import threading

BUSY_MESSAGE = 'Failed to open "out" (alsa); Failed to open ALSA device "hw:0,0": Device or resource busy'


class _Handler(socketserver.StreamRequestHandler):
    # Unbuffered reads, so select() on the socket sees every pending line.
    rbufsize = 0

    def handle(self) -> None:
        server: FakeMpdServer = self.server.fake  # type: ignore[attr-defined]
        client = server._register(self)
        try:
            self._serve(server, client)
        except OSError:
            return
        finally:
            server._unregister(client)

    def _serve(self, server: FakeMpdServer, client: dict) -> None:
        self.wfile.write(b"OK MPD 0.23.12\n")
        in_list = False
        batch: list[str] = []
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8").rstrip("\n")
            if line == "noidle":
                continue  # MPD ignores noidle outside idle
            if not in_list and (line == "idle" or line.startswith("idle ")):
                server._record(line)
                wanted = {part.strip('"') for part in line.split()[1:]}
                if not self._idle(server, client, wanted):
                    return
                continue
            if line == "command_list_begin":
                in_list, batch = True, []
                continue
            if line == "command_list_end":
                in_list = False
                reply = server.run_batch(batch)
                self.wfile.write(reply.encode("utf-8"))
                continue
            if in_list:
                batch.append(line)
                continue
            if server.drop_next_connection:
                server.drop_next_connection = False
                return
            self.wfile.write(server.run_batch([line]).encode("utf-8"))

    def _idle(self, server: FakeMpdServer, client: dict, wanted: set[str]) -> bool:
        """Answer idle; False when the connection must close."""
        while not server._closing:
            changed = server._take_events(client, wanted)
            if changed:
                self._write_changed(changed)
                return True
            ready, _, _ = select.select([self.connection], [], [], 0.02)
            if not ready:
                continue
            raw = self.rfile.readline()
            if not raw:
                return False
            if raw.decode("utf-8").rstrip("\n") != "noidle":
                return False  # MPD closes a client that sends anything else
            self._write_changed(server._take_events(client, wanted))
            return True
        return False

    def _write_changed(self, changed: list[str]) -> None:
        lines = "".join(f"changed: {name}\n" for name in changed)
        self.wfile.write(f"{lines}OK\n".encode("utf-8"))


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class FakeMpdServer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.queue: list[str] = []
        self.state = "stop"
        self.elapsed = 0.0
        self.duration = 200.0
        self.error: str | None = None
        self.busy = False
        self.commands: list[str] = []
        self.drop_next_connection = False
        self.volume: int | None = None
        self.reject_setvol = False
        self.reject_status = False
        self._clients: list[dict] = []
        self._clients_lock = threading.Lock()
        self._closing = False
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.fake = self  # type: ignore[attr-defined]
        self.host, self.port = self._server.server_address
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._closing = True
        self.drop_connections()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> FakeMpdServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- test controls -------------------------------------------------

    def finish_track(self) -> None:
        """Natural end of the (only) queued track: MPD goes to ``stop``."""
        with self._lock:
            self.state = "stop"
            self.elapsed = 0.0

    def set_volume(self, volume: int | None) -> None:
        """Change the volume the way another client or the mixer would."""
        with self._lock:
            self.volume = volume
        self._notify("mixer")

    def drop_connections(self) -> None:
        """Cut every client connection, as a restarting MPD would."""
        with self._clients_lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client["handler"].connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def connection_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    def commands_named(self, name: str) -> list[str]:
        with self._lock:
            return [item for item in self.commands if item.split(" ", 1)[0] == name]

    # -- clients and idle events ---------------------------------------

    def _register(self, handler: _Handler) -> dict:
        client = {"handler": handler, "pending": []}
        with self._clients_lock:
            self._clients.append(client)
        return client

    def _unregister(self, client: dict) -> None:
        with self._clients_lock:
            if client in self._clients:
                self._clients.remove(client)

    def _notify(self, subsystem: str) -> None:
        with self._clients_lock:
            for client in self._clients:
                if subsystem not in client["pending"]:
                    client["pending"].append(subsystem)

    def _take_events(self, client: dict, wanted: set[str]) -> list[str]:
        with self._clients_lock:
            hits = [name for name in client["pending"] if not wanted or name in wanted]
            client["pending"] = [name for name in client["pending"] if name not in hits]
        return hits

    def _record(self, line: str) -> None:
        with self._lock:
            self.commands.append(line)

    # -- protocol ------------------------------------------------------

    def run_batch(self, lines: list[str]) -> str:
        out: list[str] = []
        with self._lock:
            for line in lines:
                self.commands.append(line)
                name, _, rest = line.partition(" ")
                args = [part.strip('"') for part in rest.split(" ") if part]
                reply = self._run(name, args)
                if reply.startswith("ACK"):
                    return reply
                out.append(reply)
        return "".join(out) + "OK\n"

    def _open_output(self) -> None:
        if self.busy:
            self.state = "pause"
            self.error = BUSY_MESSAGE
        else:
            self.state = "play"
            self.error = None

    def _run(self, name: str, args: list[str]) -> str:
        if name == "ping":
            return ""
        if name == "status":
            if self.reject_status:
                return "ACK [4@0] {status} you don't have permission\n"
            volume = -1 if self.volume is None else self.volume
            lines = [f"volume: {volume}", "repeat: 0", f"state: {self.state}"]
            if self.queue:
                lines.append("song: 0")
                lines.append(f"elapsed: {self.elapsed:.3f}")
                lines.append(f"duration: {self.duration:.3f}")
            if self.error:
                lines.append(f"error: {self.error}")
            return "\n".join(lines) + "\n"
        if name == "currentsong":
            return f"file: {self.queue[0]}\n" if self.queue else ""
        if name == "clear":
            self.queue = []
            self.state = "stop"
            self.elapsed = 0.0
            return ""
        if name == "add":
            if not args:
                return "ACK [2@0] {add} wrong number of arguments\n"
            if args[0].endswith("missing.flac"):
                return "ACK [50@0] {add} No such file or directory\n"
            self.queue.append(args[0])
            return ""
        if name == "play":
            if not self.queue:
                return "ACK [50@0] {play} Bad song index\n"
            self.elapsed = 0.0
            self._open_output()
            return ""
        if name == "seek":
            if not self.queue:
                return "ACK [50@0] {seek} Bad song index\n"
            self.elapsed = float(args[1])
            self._open_output()
            return ""
        if name == "seekcur":
            self.elapsed = float(args[0])
            return ""
        if name == "pause":
            want_pause = args[0] == "1" if args else self.state == "play"
            if want_pause:
                if self.state == "play":
                    self.state = "pause"
            elif self.state == "pause":
                self._open_output()
            return ""
        if name == "stop":
            self.state = "stop"
            self.elapsed = 0.0
            return ""
        if name == "clearerror":
            self.error = None
            return ""
        if name == "setvol":
            if self.volume is None:
                return "ACK [52@0] {setvol} No mixer\n"
            if self.reject_setvol:
                return "ACK [52@0] {setvol} All outputs are disabled\n"
            self.volume = max(0, min(100, int(args[0])))
            self._notify("mixer")
            return ""
        return f"ACK [5@0] {{{name}}} unknown command\n"
