"""死信按 id 选择性清理：SQLiteQueue.purge_dead(ids=...) 与 worker --purge-dead-ids。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from orchestra.mq import SQLiteQueue

SRC = Path(__file__).resolve().parents[1] / "src"


def _seed_dead(q: SQLiteQueue, topic: str, n: int) -> list[int]:
    ids = []
    for i in range(n):
        mid = q.publish(topic, {"task_id": f"{topic}-{i}"})
        q.consume(topic)
        q.nack(mid, requeue=False)
        ids.append(mid)
    return ids


class TestPurgeDeadIds(unittest.TestCase):
    def test_purge_only_selected_dead(self):
        q = SQLiteQueue()
        try:
            d = _seed_dead(q, "scan", 3)
            ready = q.publish("scan", {"task_id": "r"})
            n = q.purge_dead("scan", ids=[d[0], d[2]])
            self.assertEqual(n, 2)
            self.assertEqual([m.id for m in q.dead_letters("scan")], [d[1]])
            # ready 消息不受影响
            got = q.consume("scan")
            assert got is not None
            self.assertEqual(got.id, ready)
        finally:
            q.close()

    def test_duplicate_and_unknown_ids_ignored(self):
        q = SQLiteQueue()
        try:
            d = _seed_dead(q, "scan", 2)
            ready = q.publish("scan", {"task_id": "r"})
            n = q.purge_dead("scan", ids=[d[0], d[0], ready, 9999])
            self.assertEqual(n, 1)
            self.assertEqual([m.id for m in q.dead_letters("scan")], [d[1]])
            got = q.consume("scan")
            assert got is not None
            self.assertEqual(got.id, ready)
        finally:
            q.close()

    def test_empty_ids_is_noop_not_delete_all(self):
        q = SQLiteQueue()
        try:
            _seed_dead(q, "scan", 2)
            self.assertEqual(q.purge_dead("scan", ids=[]), 0)
            self.assertEqual(len(q.dead_letters("scan")), 2)
        finally:
            q.close()

    def test_invalid_ids_raise_and_delete_nothing(self):
        q = SQLiteQueue()
        try:
            _seed_dead(q, "scan", 2)
            for bad in ([0], [-1], [1, 0], ["3"], [True], [1.5]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    q.purge_dead("scan", ids=bad)
            self.assertEqual(len(q.dead_letters("scan")), 2)
        finally:
            q.close()

    def test_ids_respect_topic_filter(self):
        q = SQLiteQueue()
        try:
            a = _seed_dead(q, "scan", 1)[0]
            b = _seed_dead(q, "other", 1)[0]
            n = q.purge_dead("scan", ids=[a, b])
            self.assertEqual(n, 1)
            self.assertEqual(q.dead_letters("scan"), [])
            self.assertEqual([m.id for m in q.dead_letters("other")], [b])
        finally:
            q.close()


class TestWorkerPurgeDeadIdsCli(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {**os.environ, "PYTHONPATH": str(SRC)}

    def _run(self, db: Path, spans: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, "-m", "orchestra.worker",
                "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                *extra,
            ],
            check=False, capture_output=True, text=True, env=self._env(), timeout=30,
        )

    def _seed(self, db: Path, n: int = 3):
        q = SQLiteQueue(str(db))
        try:
            dead = _seed_dead(q, "scan", n)
            other = _seed_dead(q, "other", 1)[0]
            return dead, other
        finally:
            q.close()

    def _dead_ids(self, db: Path, topic: str = "scan") -> list[int]:
        q = SQLiteQueue(str(db))
        try:
            return [m.id for m in q.dead_letters(topic)]
        finally:
            q.close()

    def test_cli_purges_selected_ids(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            dead, _ = self._seed(db, 3)
            res = self._run(db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", f"{dead[0]},{dead[2]}")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(
                lines,
                [{"action": "purge-dead", "topic": "scan", "count": 2, "ids": [dead[0], dead[2]]}],
            )
            self.assertEqual(self._dead_ids(db), [dead[1]])

    def test_cli_only_touches_target_topic(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            dead, other = self._seed(db, 1)
            res = self._run(db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", f"{dead[0]},{other}")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(lines[0]["count"], 1)
            self.assertEqual(self._dead_ids(db), [])
            self.assertEqual(self._dead_ids(db, "other"), [other])

    def test_cli_unknown_id_reports_zero(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            self._seed(db, 1)
            res = self._run(db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", "9999")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(
                lines, [{"action": "purge-dead", "topic": "scan", "count": 0, "ids": [9999]}]
            )
            self.assertEqual(len(self._dead_ids(db)), 1)

    def test_cli_invalid_format_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            self._seed(db, 2)
            for bad in ("1,a", "1,,2", "0", "-1", "1, 2", ","):
                with self.subTest(bad=bad):
                    res = self._run(db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", bad)
                    self.assertEqual(res.returncode, 2)
                    self.assertIn("--purge-dead-ids", res.stderr)
                    self.assertEqual(res.stdout, "")
            self.assertEqual(len(self._dead_ids(db)), 2)

    def test_cli_conflicts_with_other_dead_ops(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            dead, _ = self._seed(db, 1)
            for flag in ("--list-dead", "--redrive-dead", "--purge-dead", "--stats"):
                with self.subTest(flag=flag):
                    res = self._run(
                        db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", str(dead[0]), flag
                    )
                    self.assertEqual(res.returncode, 2)
                    self.assertIn("--purge-dead-ids", res.stderr)
                    self.assertEqual(res.stdout, "")
            self.assertEqual(self._dead_ids(db), dead)

    def test_cli_duplicate_ids_reported_once(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            dead = self._seed(db, 1)[0]
            res = self._run(db, Path(td) / "s.jsonl", "--max", "0", "--purge-dead-ids", f"{dead[0]},{dead[0]}")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(lines[0]["count"], 1)
            self.assertEqual(lines[0]["ids"], [dead[0], dead[0]])


if __name__ == "__main__":
    unittest.main()
