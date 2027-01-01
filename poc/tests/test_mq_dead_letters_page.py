"""死信分页查询：SQLiteQueue.dead_letters(limit/offset) 与 worker --list-dead。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from orchestra.mq import SQLiteQueue


class TestDeadLettersPaging(unittest.TestCase):
    def _dead(self, q: SQLiteQueue, topic: str = "scan", n: int = 1) -> list[int]:
        ids = []
        for i in range(n):
            mid = q.publish(
                topic,
                {"task_id": f"t{i}"},
                {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"},
            )
            q.consume(topic)
            q.nack(mid, requeue=False)
            ids.append(mid)
        return ids

    def test_default_returns_all_ascending(self):
        q = SQLiteQueue()
        ids = self._dead(q, n=3)
        self.assertEqual([m.id for m in q.dead_letters()], ids)
        q.close()

    def test_limit_and_offset(self):
        q = SQLiteQueue()
        ids = self._dead(q, n=4)
        self.assertEqual([m.id for m in q.dead_letters(limit=2)], ids[:2])
        self.assertEqual([m.id for m in q.dead_letters(offset=1)], ids[1:])
        self.assertEqual([m.id for m in q.dead_letters(limit=1, offset=1)], ids[1:2])
        self.assertEqual(q.dead_letters(limit=0), [])
        self.assertEqual(q.dead_letters(offset=99), [])
        q.close()

    def test_topic_filter_with_pagination(self):
        q = SQLiteQueue()
        scan_ids = self._dead(q, topic="scan", n=3)
        other_ids = self._dead(q, topic="other", n=2)
        self.assertEqual([m.id for m in q.dead_letters("scan", limit=2, offset=1)], scan_ids[1:])
        self.assertEqual([m.id for m in q.dead_letters("other")], other_ids)
        self.assertEqual(q.dead_letters("missing"), [])
        q.close()

    def test_invalid_arguments(self):
        q = SQLiteQueue()
        with self.assertRaises(ValueError):
            q.dead_letters(limit=-1)
        with self.assertRaises(ValueError):
            q.dead_letters(offset=-1)
        q.close()

    def test_payload_headers_and_attempts_preserved(self):
        q = SQLiteQueue()
        mid = self._dead(q, n=1)[0]
        m = q.dead_letters()[0]
        self.assertEqual(m.id, mid)
        self.assertEqual(m.attempts, 1)
        self.assertTrue(m.traceparent().startswith("00-"))
        self.assertIn("task_id", m.payload)
        q.close()

    def test_paging_does_not_change_queue_state(self):
        q = SQLiteQueue()
        ids = self._dead(q, n=3)
        q.dead_letters(limit=1, offset=1)
        self.assertEqual([m.id for m in q.dead_letters()], ids)
        self.assertEqual(q.stats(), {"dead": 3})
        q.close()


class TestWorkerListDeadCli(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {**os.environ, "PYTHONPATH": str(SRC)}

    def _seed(self, db: Path, n: int, topic: str = "scan") -> list[int]:
        q = SQLiteQueue(str(db))
        ids = []
        for i in range(n):
            mid = q.publish(topic, {"task_id": f"t{i}"}, {"traceparent": "00-" + "c" * 32 + "-" + "d" * 16 + "-01"})
            q.consume(topic)
            q.nack(mid, requeue=False)
            ids.append(mid)
        q.close()
        return ids

    def _run(self, db: Path, spans: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, "-m", "orchestra.worker",
                "--queue", str(db), "--topic", "scan", "--spans", str(spans), "--max", "0",
                "--list-dead", *extra,
            ],
            capture_output=True, text=True, env=self._env(), timeout=30, check=False,
        )

    def test_list_dead_limit_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            ids = self._seed(db, 3)
            res = self._run(db, spans, "--dead-limit", "2")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["action"] for x in lines], ["dead-letter", "dead-letter", "list-dead"])
            self.assertEqual([x["id"] for x in lines[:2]], ids[:2])
            self.assertEqual(lines[0]["topic"], "scan")
            self.assertEqual(lines[0]["attempts"], 1)
            self.assertTrue(lines[0]["traceparent"].startswith("00-"))
            self.assertEqual(lines[0]["payload"], {"task_id": "t0"})
            self.assertEqual(
                lines[-1], {"action": "list-dead", "topic": "scan", "count": 2, "offset": 0, "limit": 2}
            )
            # 只读操作：死信数量不变
            q = SQLiteQueue(str(db))
            self.assertEqual(len(q.dead_letters()), 3)
            q.close()

    def test_list_dead_offset_and_unlimited(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            ids = self._seed(db, 3)
            res = self._run(db, spans, "--dead-limit", "0", "--dead-offset", "2")
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["id"] for x in lines[:-1]], ids[2:])
            self.assertEqual(
                lines[-1], {"action": "list-dead", "topic": "scan", "count": 1, "offset": 2, "limit": None}
            )

    def test_list_dead_empty_queue(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            res = self._run(db, spans)
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual(
                lines, [{"action": "list-dead", "topic": "scan", "count": 0, "offset": 0, "limit": 50}]
            )

    def test_negative_dead_limit_and_offset_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            for flag in ("--dead-limit", "--dead-offset"):
                with self.subTest(flag=flag):
                    res = self._run(db, spans, flag, "-1")
                    self.assertEqual(res.returncode, 2)
                    self.assertIn(flag, res.stderr)



if __name__ == "__main__":
    unittest.main()