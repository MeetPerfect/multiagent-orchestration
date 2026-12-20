"""SQLiteQueue 线程安全：多线程并发 publish / consume / extend 不丢不重。"""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.mq import SQLiteQueue


class TestMqThreadSafety(unittest.TestCase):
    def setUp(self):
        self.q = SQLiteQueue(":memory:")
        self.addCleanup(self.q.close)

    def test_concurrent_publish_no_loss(self):
        threads_n, per_thread = 8, 25
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for i in range(per_thread):
                    self.q.publish("scan", {"tid": tid, "i": i})
            except BaseException as exc:  # noqa: BLE001  收集线程里的异常给断言用
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.q.stats("scan").get("ready"), threads_n * per_thread)

    def test_concurrent_consume_no_duplicates(self):
        total = 120
        for i in range(total):
            self.q.publish("scan", {"i": i})
        seen: list[int] = []
        seen_lock = threading.Lock()
        errors: list[BaseException] = []
        stop = threading.Event()

        def consumer() -> None:
            try:
                while not stop.is_set():
                    msg = self.q.consume("scan", visibility_s=30.0)
                    if msg is None:
                        return
                    with seen_lock:
                        seen.append(int(msg.payload["i"]))
                    self.q.ack(msg.id)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=consumer) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        stop.set()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(seen), list(range(total)))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(self.q.stats("scan"), {})

    def test_extend_and_consume_from_different_threads(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan", visibility_s=5.0)
        assert msg is not None
        results: list[bool] = []

        def extend() -> None:
            results.append(self.q.extend_visibility(msg.id, 10.0, expected_attempts=msg.attempts))

        t = threading.Thread(target=extend)
        t.start()
        t.join()
        self.assertEqual(results, [True])
        self.assertIsNone(self.q.consume("scan"))

    def test_interleaved_stats_and_publish(self):
        errors: list[BaseException] = []

        def writer() -> None:
            try:
                for i in range(50):
                    self.q.publish("a", {"i": i})
                    self.q.publish("b", {"i": i})
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def reader() -> None:
            try:
                for _ in range(100):
                    self.q.stats()
                    self.q.stats("a")
                    self.q.dead_letters()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        ts = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.q.stats().get("ready"), 100)


if __name__ == "__main__":
    unittest.main()