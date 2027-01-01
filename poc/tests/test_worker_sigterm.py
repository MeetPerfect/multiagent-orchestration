"""worker 收到 SIGTERM 的软停止：处理完当前这条再退出，不丢在途确认。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from orchestra.mq import SQLiteQueue
from orchestra.worker import install_stop_handler


def _unblock_sigterm() -> None:
    """子进程默认继承调用方的信号屏蔽字（沙箱会屏蔽 SIGTERM），exec 前先解屏蔽。"""
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})


@unittest.skipUnless(os.name == "posix", "SIGTERM 软停止测试只在 POSIX 平台跑")
class TestWorkerSignalStop(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        return {**os.environ, "PYTHONPATH": str(SRC)}

    def _wait_inflight(self, q: SQLiteQueue, timeout_s: float = 5.0) -> None:
        """等在途状态出现再发信号：此时 worker 正在处理当前消息的 sleep 窗口里。"""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if q.stats("scan").get("inflight", 0) >= 1:
                time.sleep(0.05)
                return
            time.sleep(0.02)
        self.fail("消息没有进入 inflight，无法确认 worker 已开始处理")

    def test_install_stop_handler_sets_event_on_sigterm(self):
        previous = signal.getsignal(signal.SIGTERM)
        ev = threading.Event()
        try:
            self.assertTrue(install_stop_handler(ev))
            self.assertFalse(ev.is_set())
            handler = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(handler))
            # 直接调用已注册的 handler，避免依赖当前进程是否屏蔽了 SIGTERM
            handler(signal.SIGTERM, None)
            self.assertTrue(ev.is_set())
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_sigterm_finishes_current_message_then_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "spans.jsonl"
            q = SQLiteQueue(str(db))
            q.publish("scan", {"task_id": "t1", "work_s": 0.6})
            q.publish("scan", {"task_id": "t2"})
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                    "--max", "5",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self._env(),
                preexec_fn=_unblock_sigterm,  # noqa: PLW1509
            )
            try:
                self._wait_inflight(q)
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0, err)
            lines = [json.loads(x) for x in out.splitlines() if x.strip()]
            self.assertEqual(lines[0]["action"], "ack")
            self.assertEqual(lines[0]["msg"], 1)
            self.assertEqual(lines[-1], {"action": "stopped", "handled": 1})
            # 第二条没被动过，仍是 ready
            self.assertEqual(q.stats("scan"), {"ready": 1})
            q.close()

    def test_sigterm_during_failing_message_requeues_before_stop(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "spans.jsonl"
            q = SQLiteQueue(str(db))
            mid = q.publish("scan", {"task_id": "t1", "work_s": 0.6, "fail_with": "boom"})
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                    "--max", "5", "--max-attempts", "3",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self._env(),
                preexec_fn=_unblock_sigterm,  # noqa: PLW1509
            )
            try:
                self._wait_inflight(q)
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0, err)
            lines = [json.loads(x) for x in out.splitlines() if x.strip()]
            self.assertEqual(lines[0]["action"], "requeue")
            self.assertEqual(lines[-1], {"action": "stopped", "handled": 0})
            # 失败消息已 requeue 回队列，没有被丢成 dead；再次投递时 attempts 递增到 2
            ready = [m for m in [q.consume("scan", visibility_s=1.0)] if m]
            self.assertEqual(len(ready), 1)
            self.assertEqual((ready[0].id, ready[0].attempts), (mid, 2))
            q.close()

    def test_normal_run_without_signal_prints_no_stopped_line(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "q.db"
            spans = Path(td) / "spans.jsonl"
            q = SQLiteQueue(str(db))
            q.publish("scan", {"task_id": "t1"})
            q.publish("scan", {"task_id": "t2"})
            res = subprocess.run(
                [
                    sys.executable, "-m", "orchestra.worker",
                    "--queue", str(db), "--topic", "scan", "--spans", str(spans),
                    "--max", "5",
                ],
                capture_output=True, text=True, env=self._env(), timeout=20, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
            self.assertEqual([x["action"] for x in lines], ["ack", "ack"])
            self.assertEqual(q.stats("scan"), {})
            q.close()


if __name__ == "__main__":
    unittest.main()