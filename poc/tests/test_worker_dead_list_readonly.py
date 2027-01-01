"""worker --list-dead 只读语义：列出后直接退出、不消费；与重放/清理互斥。"""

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


class TestWorkerDeadListReadonly(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {**os.environ, "PYTHONPATH": str(SRC)}

    def _seed_dead(self, db: Path, n: int = 1, topic: str = "scan") -> list[int]:
        q = SQLiteQueue(str(db))
        ids = []
        for i in range(n):
            mid = q.publish(topic, {"task_id": f"d{i}"})
            q.consume(topic)
            q.nack(mid, requeue=False)
            ids.append(mid)
        q.close()
        return ids

    def _publish_ready(self, db: Path, topic: str = "scan") -> int:
        q = SQLiteQueue(str(db))
        mid = q.publish(topic, {"task_id": "r0"})
        q.close()
        return mid

    def _run(self, db: Path, spans: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, "-m", "orchestra.worker",
                "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                *extra,
            ],
            check=False, capture_output=True, text=True, env=self._env(), timeout=30,
        )

    def _stats(self, db: Path) -> dict[str, int]:
        q = SQLiteQueue(str(db))
        try:
            raw = q.stats("scan")
        finally:
            q.close()
        return {k: raw.get(k, 0) for k in ("ready", "inflight", "dead")}

    def test_list_dead_with_default_max_does_not_consume(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            self._publish_ready(db)
            res = self._run(db, spans, "--list-dead")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["action"] for x in lines], ["dead-letter", "list-dead"])
            # 默认 --max 1 也不会消费 ready 消息
            self.assertEqual(self._stats(db), {"ready": 1, "inflight": 0, "dead": 1})
            self.assertFalse(spans.exists() and spans.read_text().strip())

    def test_list_dead_with_positive_max_still_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 2)
            self._publish_ready(db)
            res = self._run(db, spans, "--max", "5", "--list-dead", "--dead-limit", "1")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["action"] for x in lines], ["dead-letter", "list-dead"])
            self.assertEqual(self._stats(db), {"ready": 1, "inflight": 0, "dead": 2})

    def test_list_dead_with_zero_max_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            res = self._run(db, spans, "--max", "0", "--list-dead")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["action"] for x in lines], ["dead-letter", "list-dead"])
            self.assertEqual(self._stats(db).get("dead"), 1)

    def test_list_dead_conflicts_with_redrive_dead(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            res = self._run(db, spans, "--list-dead", "--redrive-dead")
            self.assertEqual(res.returncode, 2)
            self.assertIn("--list-dead", res.stderr)
            self.assertEqual(res.stdout, "")
            # 被拒绝的命令不改队列
            self.assertEqual(self._stats(db), {"ready": 0, "inflight": 0, "dead": 1})

    def test_list_dead_conflicts_with_purge_dead(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            res = self._run(db, spans, "--list-dead", "--purge-dead")
            self.assertEqual(res.returncode, 2)
            self.assertIn("--list-dead", res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(self._stats(db), {"ready": 0, "inflight": 0, "dead": 1})

    def test_redrive_and_purge_conflict(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            res = self._run(db, spans, "--redrive-dead", "--purge-dead")
            self.assertEqual(res.returncode, 2)
            self.assertIn("不能同时", res.stderr)
            self.assertEqual(self._stats(db), {"ready": 0, "inflight": 0, "dead": 1})

    def test_redrive_alone_still_works(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            self._seed_dead(db, 1)
            res = self._run(db, spans, "--max", "0", "--redrive-dead")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(lines, [{"action": "redrive-dead", "topic": "scan", "count": 1}])
            self.assertEqual(self._stats(db), {"ready": 1, "inflight": 0, "dead": 0})


if __name__ == "__main__":
    unittest.main()
