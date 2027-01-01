"""worker 处理期间后台续租：VisibilityHeartbeat 与 --visibility-s。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.mq import SQLiteQueue
from orchestra.worker import VisibilityHeartbeat


class TestVisibilityHeartbeatUnit(unittest.TestCase):
    def setUp(self):
        self.q = SQLiteQueue(":memory:")
        self.addCleanup(self.q.close)

    def test_heartbeat_keeps_message_inflight(self):
        self.q.publish("scan", {"task_id": "t1"})
        msg = self.q.consume("scan", visibility_s=0.06)
        assert msg is not None
        hb = VisibilityHeartbeat(self.q, msg.id, 0.06, msg.attempts)
        hb.start()
        try:
            time.sleep(0.25)
            self.assertIsNone(self.q.consume("scan"))
        finally:
            hb.stop()
        self.assertGreater(hb.extended, 0)
        self.assertFalse(hb.lost)

    def test_stop_wakes_immediately(self):
        self.q.publish("scan", {"task_id": "t1"})
        msg = self.q.consume("scan", visibility_s=30.0)
        assert msg is not None
        hb = VisibilityHeartbeat(self.q, msg.id, 30.0, msg.attempts)
        hb.start()
        start = time.monotonic()
        hb.stop()
        self.assertLess(time.monotonic() - start, 0.5)
        self.assertEqual(hb.extended, 0)

    def test_lost_when_taken_over_by_another_worker(self):
        self.q.publish("scan", {"task_id": "t1"})
        first = self.q.consume("scan", visibility_s=0.05)
        assert first is not None
        time.sleep(0.08)
        second = self.q.consume("scan", visibility_s=5.0)
        assert second is not None
        self.assertEqual(second.attempts, 2)
        hb = VisibilityHeartbeat(self.q, first.id, 0.05, first.attempts, interval_s=0.01)
        hb.start()
        try:
            deadline = time.monotonic() + 1.0
            while not hb.lost and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(hb.lost)
            # 新持有者的租约没被旧 worker 动过
            self.assertIsNone(self.q.consume("scan"))
        finally:
            hb.stop()

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            VisibilityHeartbeat(self.q, 1, 0, 1)
        with self.assertRaises(ValueError):
            VisibilityHeartbeat(self.q, 1, 30.0, 1, interval_s=0)


class TestWorkerCliHeartbeat(unittest.TestCase):
    def _run_cli(self, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-m", "orchestra.worker", *args],
            check=False, capture_output=True, text=True, env=env, timeout=timeout,
        )

    def test_negative_visibility_rejected(self):
        r = self._run_cli(
            "--queue", ":memory:", "--topic", "scan", "--spans", "/tmp/x.jsonl", "--max", "0",
            "--visibility-s", "0",
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("--visibility-s", r.stderr)

    def test_subprocess_heartbeat_prevents_redelivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            qpath = Path(tmp) / "q.db"
            spans = Path(tmp) / "spans.jsonl"
            q = SQLiteQueue(qpath)
            try:
                q.publish("scan", {"task_id": "slow", "work_s": 1.5})
                env = dict(os.environ)
                env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
                proc = subprocess.Popen(
                    [
                        sys.executable, "-m", "orchestra.worker",
                        "--queue", str(qpath), "--topic", "scan", "--spans", str(spans),
                        "--max", "1", "--visibility-s", "0.6",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                )
                # 等 worker 取走消息进入 inflight
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and q.stats("scan").get("inflight") != 1:
                    time.sleep(0.01)
                self.assertEqual(q.stats("scan").get("inflight"), 1)
                # 超过原可见期 0.3s（约 1.5 个续租周期）之后仍应 inflight（heartbeat 已续租）
                time.sleep(1.0)
                self.assertIsNone(q.consume("scan"))
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, err)
                self.assertIn('"action": "ack"', out)
                self.assertEqual(q.stats("scan"), {})
            finally:
                q.close()


if __name__ == "__main__":
    unittest.main()