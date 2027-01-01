"""worker --stats 只读队列快照：输出 ready/inflight/dead，不消费、与其他运维参数互斥。"""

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


class TestWorkerStatsCli(unittest.TestCase):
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

    @staticmethod
    def _line(res: subprocess.CompletedProcess[str]) -> dict:
        lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
        assert len(lines) == 1, lines
        return lines[0]

    def test_empty_queue_reports_all_zero_keys(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            res = self._run(db, Path(td) / "s.jsonl", "--stats")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                self._line(res),
                {"action": "stats", "topic": "scan", "ready": 0, "inflight": 0, "dead": 0},
            )

    def test_mixed_states_with_default_max_does_not_consume(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            q = SQLiteQueue(str(db))
            try:
                for i in range(2):
                    mid = q.publish("scan", {"task_id": f"d{i}"})
                    q.consume("scan")
                    q.nack(mid, requeue=False)
                q.publish("scan", {"task_id": "r0"})
                q.publish("scan", {"task_id": "r1"})
            finally:
                q.close()
            res = self._run(db, spans, "--stats")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                self._line(res),
                {"action": "stats", "topic": "scan", "ready": 2, "inflight": 0, "dead": 2},
            )
            # 默认 --max 1 也不会消费 ready 消息，也不落 span
            q = SQLiteQueue(str(db))
            try:
                self.assertEqual(q.stats("scan"), {"ready": 2, "dead": 2})
            finally:
                q.close()
            self.assertFalse(spans.exists() and spans.read_text().strip())

    def test_counts_only_requested_topic(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            q = SQLiteQueue(str(db))
            try:
                q.publish("scan", {"task_id": "a"})
                q.publish("other", {"task_id": "b"})
                mid = q.publish("other", {"task_id": "c"})
                q.consume("other")
                q.nack(mid, requeue=False)
            finally:
                q.close()
            res = self._run(db, Path(td) / "s.jsonl", "--stats")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                self._line(res),
                {"action": "stats", "topic": "scan", "ready": 1, "inflight": 0, "dead": 0},
            )

    def test_inflight_messages_are_reported(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            q = SQLiteQueue(str(db))
            try:
                q.publish("scan", {"task_id": "a"})
                taken = q.consume("scan")
                assert taken is not None
            finally:
                q.close()
            res = self._run(db, Path(td) / "s.jsonl", "--stats")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                self._line(res),
                {"action": "stats", "topic": "scan", "ready": 0, "inflight": 1, "dead": 0},
            )

    def test_stats_conflicts_with_dead_ops(self):
        for flag in ("--list-dead", "--redrive-dead", "--purge-dead"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as td:
                db = Path(td) / "q.db"
                q = SQLiteQueue(str(db))
                try:
                    mid = q.publish("scan", {"task_id": "d0"})
                    q.consume("scan")
                    q.nack(mid, requeue=False)
                finally:
                    q.close()
                res = self._run(db, Path(td) / "s.jsonl", "--stats", flag)
                self.assertEqual(res.returncode, 2)
                self.assertIn("--stats", res.stderr)
                self.assertEqual(res.stdout, "")
                q = SQLiteQueue(str(db))
                try:
                    self.assertEqual(q.stats("scan"), {"dead": 1})
                finally:
                    q.close()

    def test_stats_with_positive_max_still_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            q = SQLiteQueue(str(db))
            try:
                q.publish("scan", {"task_id": "a"})
            finally:
                q.close()
            res = self._run(db, Path(td) / "s.jsonl", "--max", "5", "--stats")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                self._line(res),
                {"action": "stats", "topic": "scan", "ready": 1, "inflight": 0, "dead": 0},
            )
            q = SQLiteQueue(str(db))
            try:
                self.assertEqual(q.stats("scan"), {"ready": 1})
            finally:
                q.close()


if __name__ == "__main__":
    unittest.main()
