"""Work queue and memory cache behind cover art loading (#199, no GTK)."""

from __future__ import annotations

import itertools
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

log = logging.getLogger(__name__)

_Value = TypeVar("_Value")


class PriorityWorkQueue:
    """Daemon workers running keyed tasks, lowest priority value first.

    Tasks of equal priority run in the order they were added. A task that has not
    started can be reprioritized or discarded.
    """

    def __init__(self, *, workers: int, name: str) -> None:
        self._worker_count = workers
        self._name = name
        self._condition = threading.Condition()
        self._pending: dict[Hashable, tuple[int, int, Callable[[], None]]] = {}
        self._sequence = itertools.count()
        self._threads: list[threading.Thread] = []
        self._closed = False

    def put(self, key: Hashable, task: Callable[[], None], *, priority: int) -> None:
        """Add *task*, replacing a pending task with the same key."""
        with self._condition:
            if self._closed:
                return
            self._pending[key] = (priority, next(self._sequence), task)
            if len(self._threads) < self._worker_count:
                thread = threading.Thread(
                    target=self._work,
                    name=f"{self._name}-{len(self._threads)}",
                    daemon=True,
                )
                self._threads.append(thread)
                thread.start()
            self._condition.notify()

    def set_priority(self, key: Hashable, priority: int) -> None:
        with self._condition:
            entry = self._pending.get(key)
            if entry is not None:
                self._pending[key] = (priority, entry[1], entry[2])

    def discard(self, key: Hashable) -> bool:
        """Drop a pending task; False when it already started or is unknown."""
        with self._condition:
            return self._pending.pop(key, None) is not None

    def close(self) -> None:
        """Drop pending tasks and let the workers exit."""
        with self._condition:
            self._closed = True
            self._pending.clear()
            self._condition.notify_all()

    def _work(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                key = min(self._pending, key=lambda item: self._pending[item][:2])
                task = self._pending.pop(key)[2]
            try:
                task()
            except Exception:
                log.exception("Background task %r failed", key)


class ByteLruCache(Generic[_Value]):
    """Least-recently-used cache bounded by the byte size of its values.

    Not thread-safe; use it from one thread.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._entries: OrderedDict[Hashable, tuple[_Value, int]] = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def get(self, key: Hashable) -> _Value | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        self._entries.move_to_end(key)
        return entry[0]

    def put(self, key: Hashable, value: _Value, size_bytes: int) -> None:
        self.discard(key)
        if size_bytes > self._max_bytes:
            return
        self._entries[key] = (value, size_bytes)
        self._total_bytes += size_bytes
        while self._total_bytes > self._max_bytes:
            _key, (_value, size) = self._entries.popitem(last=False)
            self._total_bytes -= size

    def discard(self, key: Hashable) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._total_bytes -= entry[1]
