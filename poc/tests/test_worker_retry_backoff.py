"""worker 失败重投指数退避：retry_delay 纯函数 + --retry-backoff-s 经队列生效。"""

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
from orchestra.worker import MAX_RETRY_BACKOFF_S, retry_delay


class TestRetryDelay(unittest.TestCase):
    def test_exponential_growth(self):
        self.assertEqual(retry_delay(1, 0.5), 0.5)
        self.assertEqual(retry_delay(2, 0.5), 1.0)
        self.assertEqual(retry_delay(3, 0.5), 2.0)
        self.assertEqual(retry_delay(4, 1.0), 8.0)

    def test_capped_at_max(self):
        self.assertEqual(retry_delay(20, 1.0), MAX_RETRY_BACKOFF_S)
        self.assertEqual(retry_delay(10, 2.0, max_s=50.0), 50.0)

    def test_zero_base_means_immediate(self):
        self.assertEqual(retry_delay(5, 0.0), 0.0)

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            retry_delay(0, 1.0)
        with self.assertRaises(ValueError):
            retry_delay(1, -1.0)
        with self.assertRaises(ValueError):
            retry_delay(1, 1.0, max_s=0.0)

    def test_cli_rejects_negative_backoff(self):
        with tempfile.TemporaryDirectory() as td:
            env = {**os.environ, "PYTHONPATH": str(SRC)}
            proc = subprocess.run(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(Path(td) / "q.db"), "--topic", "t",
                    "--spans", str(Path(td) / "s.jsonl"),
                    "--retry-backoff-s", "-1",
                ],
                capture_output=True, text=True, env=env, timeout=30, check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("--retry-backoff-s", proc.stderr)

    def test_backoff_delays_requeue_in_queue(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "s.jsonl"
            env = {**os.environ, "PYTHONPATH": str(SRC)}
            q = SQLiteQueue(str(db))
            msg_id = q.publish("scan", {"task_id": "t1", "fail_with": "boom"})
            cmd = [
                sys.executable, "-m", "orchestra.worker",
                "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                "--max", "3", "--max-attempts", "3", "--retry-backoff-s", "0.25",
            ]
            first = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30, check=False)
            self.assertEqual(first.returncode, 0, first.stderr)
            lines = [json.loads(x) for x in first.stdout.splitlines() if x.strip()]
            self.assertEqual(lines[0]["action"], "requeue")
            self.assertEqual(lines[0]["delay_s"], 0.25)
            # 退避期内不可见：立刻再消费拿不到
            self.assertIsNone(q.consume("scan"))
            time.sleep(0.35)
            second = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=30, check=False)
            lines2 = [json.loads(x) for x in second.stdout.splitlines() if x.strip()]
            self.assertEqual(lines2[0]["action"], "requeue")
            self.assertEqual(lines2[0]["attempt"], 2)
            self.assertEqual(lines2[0]["delay_s"], 0.5)
            # 第二次退避 0.5s 内仍不可见，到点后可取且 attempts=3
            self.assertIsNone(q.consume("scan"))
            time.sleep(0.6)
            m = q.consume("scan")
            self.assertIsNotNone(m)
            self.assertEqual((m.id, m.attempts), (msg_id, 3))
            q.close()


if __name__ == "__main__":
    unittest.main()
