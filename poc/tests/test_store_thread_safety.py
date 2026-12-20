"""SqliteCheckpointStore 与 SqliteResultStore 的线程安全：并发读写不报错、过期计数不重复。"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.checkpoint import RunState, SqliteCheckpointStore
from orchestra.idempotency import SqliteResultStore
from orchestra.models import Status, SubtaskResult


def _result(sid: str, summary: str = "ok") -> SubtaskResult:
    return SubtaskResult(subtask_id=sid, status=Status.OK, summary=summary, tokens=1)


class TestCheckpointThreadSafety(unittest.TestCase):
    def setUp(self):
        self.store = SqliteCheckpointStore()
        self.addCleanup(self.store.close)

    def test_concurrent_put_get_distinct_tasks(self):
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for i in range(20):
                    task_id = f"t{tid}-{i}"
                    state = RunState(task_id=task_id)
                    state.mark_done(_result(f"s{i}"))
                    self.store.put(state)
                    got = self.store.get(task_id)
                    assert got is not None and f"s{i}" in got.completed
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for tid in range(6):
            for i in range(20):
                self.assertIsNotNone(self.store.get(f"t{tid}-{i}"))

    def test_concurrent_same_task_last_write_consistent(self):
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for _ in range(10):
                    state = RunState(task_id="shared")
                    state.mark_done(_result(f"from-{tid}"))
                    self.store.put(state)
                    self.store.get("shared")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        final = self.store.get("shared")
        assert final is not None
        self.assertEqual(len(final.completed), 1)

    def test_concurrent_purge_and_put(self):
        for i in range(30):
            self.store.put(RunState(task_id=f"old-{i}"))
        errors: list[BaseException] = []

        def purger() -> None:
            try:
                self.store.purge_stale(1.0, now=time.time() + 1000)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def writer() -> None:
            try:
                for i in range(30):
                    self.store.put(RunState(task_id=f"new-{i}"))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        ts = [threading.Thread(target=purger), threading.Thread(target=writer)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertIsNotNone(self.store.get("new-0"))


class TestResultStoreThreadSafety(unittest.TestCase):
    def test_concurrent_put_get_all_visible(self):
        store = SqliteResultStore()
        self.addCleanup(store.close)
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                for i in range(25):
                    key = f"k{tid}-{i}"
                    store.put(key, _result(key))
                    got = store.get(key)
                    assert got is not None and got.from_cache
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(store.count(), 200)

    def test_expired_key_deleted_once_under_concurrency(self):
        store = SqliteResultStore(ttl_s=0.02)
        self.addCleanup(store.close)
        store.put("k", _result("k"))
        time.sleep(0.05)
        barrier = threading.Barrier(8)
        results: list[SubtaskResult | None] = []
        lock = threading.Lock()

        def getter() -> None:
            barrier.wait()
            got = store.get("k")
            with lock:
                results.append(got)

        threads = [threading.Thread(target=getter) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [None] * 8)
        self.assertEqual(store.expired, 1)
        self.assertEqual(store.count(), 0)

    def test_concurrent_purge_expired(self):
        store = SqliteResultStore(ttl_s=0.01)
        self.addCleanup(store.close)
        for i in range(20):
            store.put(f"k{i}", _result(f"k{i}"))
        time.sleep(0.03)
        counts: list[int] = []

        def purger() -> None:
            counts.append(store.purge_expired())

        threads = [threading.Thread(target=purger) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(counts), 20)
        self.assertEqual(store.count(), 0)
        self.assertEqual(store.expired, 20)


if __name__ == "__main__":
    unittest.main()