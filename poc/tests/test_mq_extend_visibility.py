"""MQ 在途消息续租：extend_visibility 把可见时间推后，防止长任务被重复投递。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.mq import SQLiteQueue


class TestMqExtendVisibility(unittest.TestCase):
    def setUp(self):
        self.q = SQLiteQueue()
        self.addCleanup(self.q.close)

    def test_extend_prevents_redelivery(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan", visibility_s=0.05)
        assert msg is not None
        self.assertTrue(self.q.extend_visibility(msg.id, 5.0, expected_attempts=msg.attempts))
        time.sleep(0.09)
        self.assertIsNone(self.q.consume("scan"))
        self.q.ack(msg.id)

    def test_without_extend_message_is_redelivered(self):
        self.q.publish("scan", {"n": 1})
        first = self.q.consume("scan", visibility_s=0.05)
        assert first is not None
        time.sleep(0.09)
        again = self.q.consume("scan", visibility_s=5.0)
        assert again is not None
        self.assertEqual(again.id, first.id)
        self.assertEqual(again.attempts, 2)

    def test_extend_fails_for_ready_message(self):
        msg_id = self.q.publish("scan", {"n": 1})
        self.assertFalse(self.q.extend_visibility(msg_id, 5.0))

    def test_extend_fails_after_ack(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan")
        assert msg is not None
        self.q.ack(msg.id)
        self.assertFalse(self.q.extend_visibility(msg.id, 5.0))

    def test_expected_attempts_guards_old_worker(self):
        self.q.publish("scan", {"n": 1})
        first = self.q.consume("scan", visibility_s=0.05)
        assert first is not None
        time.sleep(0.09)
        second = self.q.consume("scan", visibility_s=5.0)
        assert second is not None
        self.assertEqual(second.attempts, 2)
        # 旧 worker 拿着 attempts=1 来续租：被拒，不能干扰新持有者
        self.assertFalse(self.q.extend_visibility(first.id, 5.0, expected_attempts=1))
        self.assertTrue(self.q.extend_visibility(second.id, 5.0, expected_attempts=2))

    def test_extend_does_not_change_state_or_attempts(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan", visibility_s=1.0)
        assert msg is not None
        self.assertTrue(self.q.extend_visibility(msg.id, 2.0, expected_attempts=1))
        # 仍为 inflight，stats 不变
        self.assertEqual(self.q.stats("scan"), {"inflight": 1})
        self.assertIsNone(self.q.consume("scan"))

    def test_multiple_extensions_accumulate(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan", visibility_s=0.05)
        assert msg is not None
        self.assertTrue(self.q.extend_visibility(msg.id, 0.06))
        time.sleep(0.02)
        self.assertTrue(self.q.extend_visibility(msg.id, 0.06))
        time.sleep(0.05)  # 距第一次续租 0.07s 已过 0.06，但第二次续租把它推到更晚
        self.assertIsNone(self.q.consume("scan"))

    def test_non_positive_visibility_rejected(self):
        self.q.publish("scan", {"n": 1})
        msg = self.q.consume("scan")
        assert msg is not None
        for bad in (0, 0.0, -1):
            with self.assertRaises(ValueError):
                self.q.extend_visibility(msg.id, bad)


if __name__ == "__main__":
    unittest.main()