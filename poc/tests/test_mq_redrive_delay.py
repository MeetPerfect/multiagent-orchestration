"""死信重放延迟可见：SQLiteQueue.redrive(delay_s=...) 与 worker --redrive-delay-s。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from orchestra.mq import SQLiteQueue


class TestRedriveDelay(unittest.TestCase):
    def _dead_message(self, q: SQLiteQueue, topic: str = "scan") -> int:
        mid = q.publish(topic, {"task_id": "t1"}, {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
        m = q.consume(topic)
        q.nack(m.id, requeue=False)
        return mid

    def test_redrive_default_is_immediate(self):
        q = SQLiteQueue()
        mid = self._dead_message(q)
        self.assertEqual(q.redrive(), 1)
        m = q.consume("scan")
        self.assertIsNotNone(m)
        self.assertEqual((m.id, m.attempts), (mid, 1))
        q.close()

    def test_redrive_delay_defers_visibility(self):
        q = SQLiteQueue()
        mid = self._dead_message(q)
        self.assertEqual(q.redrive(delay_s=0.3), 1)
        self.assertIsNone(q.consume("scan"))
        time.sleep(0.4)
        m = q.consume("scan")
        self.assertIsNotNone(m)
        self.assertEqual((m.id, m.attempts), (mid, 1))
        q.close()

    def test_redrive_delay_keeps_headers_and_resets_attempts(self):
        q = SQLiteQueue()
        mid = self._dead_message(q)
        q.redrive(delay_s=0.05)
        time.sleep(0.1)
        m = q.consume("scan")
        self.assertEqual(m.id, mid)
        self.assertEqual(m.attempts, 1)
        self.assertIsNotNone(m.traceparent())
        q.close()

    def test_redrive_delay_topic_filter(self):
        q = SQLiteQueue()
        self._dead_message(q, "scan")
        self._dead_message(q, "other")
        self.assertEqual(q.redrive("scan", delay_s=5.0), 1)
        self.assertIsNone(q.consume("scan"))
        self.assertEqual(len(q.dead_letters()), 1)
        self.assertEqual(q.dead_letters()[0].topic, "other")
        q.close()

    def test_redrive_negative_delay_treated_as_immediate(self):
        q = SQLiteQueue()
        self._dead_message(q)
        self.assertEqual(q.redrive(delay_s=-2.0), 1)
        self.assertIsNotNone(q.consume("scan"))
        q.close()

    def test_cli_rejects_negative_redrive_delay(self):
        with tempfile.TemporaryDirectory() as td:
            env = {**os.environ, "PYTHONPATH": str(SRC)}
            proc = subprocess.run(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(Path(td) / "q.db"), "--topic", "t",
                    "--spans", str(Path(td) / "s.jsonl"),
                    "--redrive-delay-s", "-0.5",
                ],
                capture_output=True, text=True, env=env, timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("--redrive-delay-s", proc.stderr)

    def test_cli_redrive_dead_with_delay(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            env = {**os.environ, "PYTHONPATH": str(SRC)}
            q = SQLiteQueue(str(db))
            q.publish("scan", {"task_id": "t1", "fail_with": "boom"})
            m = q.consume("scan")
            q.nack(m.id, requeue=False)
            proc = subprocess.run(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                    "--max", "0", "--redrive-dead", "--redrive-delay-s", "0.3",
                ],
                capture_output=True, text=True, env=env, timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            line = json.loads(proc.stdout.splitlines()[0])
            self.assertEqual((line["action"], line["count"], line["delay_s"]), ("redrive-dead", 1, 0.3))
            self.assertIsNone(q.consume("scan"))
            time.sleep(0.4)
            m2 = q.consume("scan")
            self.assertIsNotNone(m2)
            self.assertEqual(m2.attempts, 1)
            q.close()


if __name__ == "__main__":
    unittest.main()
