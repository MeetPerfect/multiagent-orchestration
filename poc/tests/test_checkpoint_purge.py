"""checkpoint 过期清理：只保留最近 N 天续跑状态，老行不永久留在表里。"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.checkpoint import NullCheckpointStore, RunState, SqliteCheckpointStore


def touch(store: SqliteCheckpointStore, task_id: str, updated_at: float) -> None:
    store._conn.execute("UPDATE run_state SET updated_at = ? WHERE task_id = ?", (updated_at, task_id))
    store._conn.commit()


class TestCheckpointPurge(unittest.TestCase):
    def make(self) -> SqliteCheckpointStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SqliteCheckpointStore(Path(tmp.name) / "ckpt.db")
        self.addCleanup(store.close)
        return store

    def test_purge_empty_returns_zero(self):
        self.assertEqual(self.make().purge_stale(3600), 0)

    def test_purge_deletes_old_keeps_new(self):
        s = self.make()
        s.put(RunState(task_id="old"))
        s.put(RunState(task_id="new"))
        touch(s, "old", 1000.0)
        touch(s, "new", 5000.0)
        removed = s.purge_stale(2000, now=6000.0)  # cutoff=4000
        self.assertEqual(removed, 1)
        self.assertIsNone(s.get("old"))
        self.assertIsNotNone(s.get("new"))

    def test_cutoff_boundary_kept(self):
        s = self.make()
        s.put(RunState(task_id="edge"))
        touch(s, "edge", 4000.0)
        self.assertEqual(s.purge_stale(2000, now=6000.0), 0)
        self.assertIsNotNone(s.get("edge"))

    def test_purge_is_idempotent_on_second_call(self):
        s = self.make()
        s.put(RunState(task_id="old"))
        touch(s, "old", 1000.0)
        self.assertEqual(s.purge_stale(2000, now=6000.0), 1)
        self.assertEqual(s.purge_stale(2000, now=6000.0), 0)

    def test_purged_state_can_be_recreated(self):
        s = self.make()
        s.put(RunState(task_id="t1"))
        touch(s, "t1", 1000.0)
        s.purge_stale(2000, now=6000.0)
        self.assertIsNone(s.get("t1"))
        s.put(RunState(task_id="t1"))
        self.assertIsNotNone(s.get("t1"))

    def test_non_positive_age_rejected(self):
        s = self.make()
        with self.assertRaises(ValueError):
            s.purge_stale(0)
        with self.assertRaises(ValueError):
            s.purge_stale(-1)

    def test_null_store_noop_and_validates(self):
        n = NullCheckpointStore()
        self.assertEqual(n.purge_stale(60), 0)
        with self.assertRaises(ValueError):
            n.purge_stale(0)

    def test_now_defaults_to_current_time(self):
        s = self.make()
        s.put(RunState(task_id="t1"))
        touch(s, "t1", time.time() - 7200)
        self.assertEqual(s.purge_stale(3600), 1)


if __name__ == "__main__":
    unittest.main()
