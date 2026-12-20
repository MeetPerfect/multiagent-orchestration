"""poll 模式轮询工单遇到网关 429/5xx：有限次重试，耗尽或 4xx 仍 fail-closed。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval import ApprovalRequest
from orchestra.approval_webhook import POLL_RETRYABLE_STATUS, WebhookApprovalGate


def _req() -> ApprovalRequest:
    return ApprovalRequest(task_id="t1", subtask_id="s1", kind="exec", role="ops", summary="高危命令")


def _json(payload: dict) -> bytes:
    return json.dumps(payload).encode("utf-8")


class _ScriptedTransport:
    """按脚本依次返回 (status, body)，记录每次调用。"""

    def __init__(self, responses: list[tuple[int, bytes]]):
        self.responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url))
        if not self.responses:
            raise AssertionError("脚本已耗尽，调用次数超出预期")
        return self.responses.pop(0)


class TestPollRetry(unittest.IsolatedAsyncioTestCase):
    async def test_transient_503_then_approved(self):
        created = _json({"ticket_id": "abc"})
        t = _ScriptedTransport(
            [
                (202, created),
                (503, b"busy"),
                (502, b"bad gateway"),
                (200, _json({"status": "pending"})),
                (200, _json({"status": "approved", "operator": "alice", "reason": "ok"})),
            ]
        )
        gate = WebhookApprovalGate("http://gw/api/approvals", mode="poll", poll_interval_s=0, transport=t)
        decision = await gate.request(_req())
        self.assertTrue(decision.approved)
        self.assertEqual(decision.operator, "alice")
        self.assertEqual(len(t.calls), 5)

    async def test_errors_exhausted_fail_closed(self):
        t = _ScriptedTransport(
            [
                (202, _json({"ticket_id": "abc"})),
                (503, b""),
                (503, b""),
                (429, b"slow down"),
            ]
        )
        gate = WebhookApprovalGate(
            "http://gw/api/approvals", mode="poll", poll_interval_s=0, poll_max_errors=2, transport=t
        )
        decision = await gate.request(_req())
        self.assertFalse(decision.approved)
        self.assertEqual(decision.operator, "fail-closed")
        self.assertIn("HTTP 429", decision.reason)
        # POST 建单 1 次 + GET 3 次（首次 + 2 次重试）
        self.assertEqual(len(t.calls), 4)

    async def test_error_counter_resets_after_success(self):
        t = _ScriptedTransport(
            [
                (202, _json({"ticket_id": "abc"})),
                (503, b""),
                (503, b""),  # 连错 2 次刚够额度
                (200, _json({"status": "pending"})),
                (503, b""),
                (503, b""),
                (200, _json({"status": "approved"})),
            ]
        )
        gate = WebhookApprovalGate(
            "http://gw/api/approvals", mode="poll", poll_interval_s=0, poll_max_errors=2, transport=t
        )
        decision = await gate.request(_req())
        self.assertTrue(decision.approved)

    async def test_client_error_fails_immediately(self):
        for status in (400, 401, 403, 404):
            t = _ScriptedTransport([(202, _json({"ticket_id": "abc"})), (status, b"")])
            gate = WebhookApprovalGate(
                "http://gw/api/approvals", mode="poll", poll_interval_s=0, poll_max_errors=3, transport=t
            )
            decision = await gate.request(_req())
            self.assertFalse(decision.approved, status)
            self.assertIn(f"HTTP {status}", decision.reason)
            self.assertEqual(len(t.calls), 2, status)

    async def test_zero_retries_denies_on_first_error(self):
        t = _ScriptedTransport([(202, _json({"ticket_id": "abc"})), (503, b"")])
        gate = WebhookApprovalGate(
            "http://gw/api/approvals", mode="poll", poll_interval_s=0, poll_max_errors=0, transport=t
        )
        decision = await gate.request(_req())
        self.assertFalse(decision.approved)
        self.assertEqual(len(t.calls), 2)

    async def test_post_not_retried_on_503(self):
        t = _ScriptedTransport([(503, b"")])
        gate = WebhookApprovalGate(
            "http://gw/api/approvals", mode="poll", poll_interval_s=0, poll_max_errors=3, transport=t
        )
        decision = await gate.request(_req())
        self.assertFalse(decision.approved)
        self.assertEqual(len(t.calls), 1)

    async def test_negative_poll_max_errors_rejected(self):
        with self.assertRaises(ValueError):
            WebhookApprovalGate("http://gw", mode="poll", poll_max_errors=-1)

    def test_retryable_status_set(self):
        self.assertEqual(POLL_RETRYABLE_STATUS, frozenset({429, 500, 502, 503, 504}))
        self.assertNotIn(400, POLL_RETRYABLE_STATUS)
        self.assertNotIn(404, POLL_RETRYABLE_STATUS)


if __name__ == "__main__":
    unittest.main()