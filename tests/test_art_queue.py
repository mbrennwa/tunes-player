"""Tests for the cover art work queue and memory cache (#199)."""

from __future__ import annotations

import threading
import unittest

from tunes_player.core.art_queue import ByteLruCache, PriorityWorkQueue


class PriorityWorkQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.queue = PriorityWorkQueue(workers=1, name="test")
        self.addCleanup(self.queue.close)
        self.ran: list[str] = []
        # Hold the only worker so that later tasks stay pending.
        self.release = threading.Event()
        started = threading.Event()

        def block() -> None:
            started.set()
            self.release.wait(5)

        self.queue.put("block", block, priority=0)
        self.assertTrue(started.wait(5))

    def _put(self, name: str, priority: int) -> None:
        self.queue.put(name, lambda: self.ran.append(name), priority=priority)

    def _drain(self) -> list[str]:
        done = threading.Event()
        self.queue.put("done", done.set, priority=99)
        self.release.set()
        self.assertTrue(done.wait(5))
        return self.ran

    def test_runs_by_priority_then_insertion_order(self) -> None:
        self._put("prefetch", 1)
        self._put("first", 0)
        self._put("second", 0)

        self.assertEqual(self._drain(), ["first", "second", "prefetch"])

    def test_discarded_task_does_not_run(self) -> None:
        self._put("unwanted", 0)
        self._put("wanted", 0)

        self.assertTrue(self.queue.discard("unwanted"))
        self.assertFalse(self.queue.discard("block"))

        self.assertEqual(self._drain(), ["wanted"])

    def test_priority_can_change_while_pending(self) -> None:
        self._put("a", 1)
        self._put("b", 1)
        self.queue.set_priority("b", 0)

        self.assertEqual(self._drain(), ["b", "a"])

    def test_failing_task_does_not_stop_the_worker(self) -> None:
        def fail() -> None:
            raise RuntimeError("boom")

        self.queue.put("fail", fail, priority=0)
        self._put("after", 0)

        with self.assertLogs("tunes_player.core.art_queue", level="ERROR"):
            self.assertEqual(self._drain(), ["after"])


class ByteLruCacheTests(unittest.TestCase):
    def test_evicts_least_recently_used_by_size(self) -> None:
        cache: ByteLruCache[str] = ByteLruCache(100)
        cache.put("a", "A", 40)
        cache.put("b", "B", 40)
        self.assertEqual(cache.get("a"), "A")

        cache.put("c", "C", 40)

        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), "A")
        self.assertEqual(cache.total_bytes, 80)

    def test_replacing_and_discarding_keep_the_total_correct(self) -> None:
        cache: ByteLruCache[str] = ByteLruCache(100)
        cache.put("a", "A", 40)
        cache.put("a", "A2", 60)
        self.assertEqual(cache.total_bytes, 60)

        cache.discard("a")
        cache.discard("missing")

        self.assertEqual(cache.total_bytes, 0)

    def test_value_larger_than_the_cache_is_not_stored(self) -> None:
        cache: ByteLruCache[str] = ByteLruCache(100)
        cache.put("a", "A", 40)

        cache.put("huge", "H", 101)

        self.assertIsNone(cache.get("huge"))
        self.assertEqual(cache.get("a"), "A")


if __name__ == "__main__":
    unittest.main()
