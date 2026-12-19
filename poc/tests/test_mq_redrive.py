"""死信重放（redrive）与删除（purge_dead）：失败到上限进死信后，运维能让它重新被消费。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.mq import SQLiteQueue

TP = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


def run_worker(queue: str, spans: str, *, max_n: int, topic: str = "scan", extra: list[str] | None = None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable, "-m", "orchestra.worker",
        "--queue", queue, "--topic", topic, "--spans", spans, "--max", str(max_n),
    ] + (extra or [])
    return subprocess.run(cmd, check=False, capture_output=True, text=True, env=env, timeout=120)


def dead_message(queue: SQLiteQueue, topic: str = "scan", *, fail_with: str = "boom") -> int:
    mid = queue.publish(topic, {"task_id": "t1", "fail_with": fail_with}, {"traceparent": TP})
    msg = queue.consume(topic)
    assert msg is not None
    queue.nack(msg.id, requeue=False)
    return mid


class TestRedrive(unittest.TestCase):
    def setUp(self):
        self.q = SQLiteQueue(":memory:")
        self.addCleanup(self.q.close)

    def test_redrive_empty_returns_zero(self):
        self.assertEqual(self.q.redrive(), 0)

    def test_redrive_ready_and_stats(self):
        dead_message(self.q)
        self.assertEqual(self.q.stats("scan").get("dead"), 1)
        self.assertEqual(self.q.redrive("scan"), 1)
        stats = self.q.stats("scan")
        self.assertEqual(stats.get("ready"), 1)
        self.assertIsNone(stats.get("dead"))
        self.assertEqual(self.q.dead_letters(), [])
        msg = self.q.consume("scan")
        self.assertIsNotNone(msg)
        self.assertEqual(msg.attempts, 1)  # attempts 已归零，重新从 1 计

    def test_redrive_keeps_traceparent(self):
        tp = TP
        self.q.publish("scan", {"task_id": "t1", "fail_with": "boom"}, {"traceparent": tp})
        msg = self.q.consume("scan")
        self.q.nack(msg.id, requeue=False)
        self.q.redrive("scan")
        again = self.q.consume("scan")
        self.assertIsNotNone(again)
        self.assertEqual(again.traceparent(), tp)

    def test_redrive_filters_by_topic(self):
        dead_message(self.q, "scan")
        dead_message(self.q, "other")
        self.assertEqual(self.q.redrive("scan"), 1)
        self.assertEqual(len(self.q.dead_letters("other")), 1)
        self.assertEqual(self.q.dead_letters("scan"), [])

    def test_purge_dead_only_deletes_dead(self):
        dead_message(self.q)
        self.q.publish("scan", {"task_id": "alive"})
        self.assertEqual(self.q.purge_dead("scan"), 1)
        self.assertEqual(self.q.dead_letters("scan"), [])
        self.assertEqual(self.q.stats("scan").get("ready"), 1)

    def test_redrive_then_consume_fails_again_into_dead(self):
        dead_message(self.q)
        self.q.redrive("scan")
        msg = self.q.consume("scan")
        self.q.nack(msg.id, requeue=False)
        self.assertEqual(len(self.q.dead_letters("scan")), 1)


class TestWorkerDeadLetterCli(unittest.TestCase):
    def test_cli_redrive_dead(self):
        with tempfile.TemporaryDirectory() as d:
            qpath = str(Path(d) / "q.db")
            spans = str(Path(d) / "spans.jsonl")
            q = SQLiteQueue(qpath)
            q.publish("scan", {"task_id": "a", "fail_with": "boom"})
            q.publish("scan", {"task_id": "b", "fail_with": "boom"})
            q.close()
            # max-attempts 1：第一次失败即进死信（--max 3 但队列只 2 条，各处理一次后退出）
            proc = run_worker(qpath, spans, max_n=3, extra=["--max-attempts", "1"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            q = SQLiteQueue(qpath)
            self.assertEqual(q.stats("scan").get("dead"), 2)
            q.close()
            # --max 0：只做重放，不消费
            proc = run_worker(qpath, spans, max_n=0, extra=["--redrive-dead"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertIn({"action": "redrive-dead", "topic": "scan", "count": 2}, events)
            q = SQLiteQueue(qpath)
            stats = q.stats("scan")
            self.assertEqual(stats.get("ready"), 2)
            self.assertIsNone(stats.get("dead"))
            q.close()
            # 重放后能再次被消费（payload 仍旧失败 → 再进死信，证明真的走完整条链路）
            proc = run_worker(qpath, spans, max_n=2, extra=["--max-attempts", "1"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            actions = [json.loads(line).get("action") for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(actions, ["dead", "dead"])

    def test_cli_purge_dead(self):
        with tempfile.TemporaryDirectory() as d:
            qpath = str(Path(d) / "q.db")
            spans = str(Path(d) / "spans.jsonl")
            q = SQLiteQueue(qpath)
            q.publish("scan", {"task_id": "a", "fail_with": "boom"})
            q.close()
            proc = run_worker(qpath, spans, max_n=1, extra=["--max-attempts", "1"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            proc = run_worker(qpath, spans, max_n=0, extra=["--purge-dead"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertIn({"action": "purge-dead", "topic": "scan", "count": 1}, events)
            q = SQLiteQueue(qpath)
            self.assertEqual(q.dead_letters("scan"), [])
            self.assertEqual(q.stats("scan"), {})
            q.close()


if __name__ == "__main__":
    unittest.main()
