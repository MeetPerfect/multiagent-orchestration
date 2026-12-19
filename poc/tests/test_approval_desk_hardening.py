"""审批台 HTTP 加固：token 常数时间比较、请求体上限 413、非法 Content-Length 400。"""

from __future__ import annotations

import http.client
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import MAX_BODY_BYTES, ApprovalDesk, ApprovalDeskServer


class TestApprovalDeskHardening(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok-123")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def _req(self, method: str, path: str, body: bytes | dict | None, headers: dict[str, str]):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        conn.close()
        payload = json.loads(data.decode("utf-8")) if data else {}
        return status, payload

    def _auth(self) -> dict[str, str]:
        return {"Authorization": "Bearer tok-123", "Content-Type": "application/json"}

    def test_valid_token_accepted(self):
        status, body = self._req("POST", "/api/approvals", {"task_id": "t1"}, self._auth())
        self.assertEqual(status, 202)
        self.assertEqual(body["status"], "pending")
        self.assertEqual(len(self.desk.all()), 1)

    def test_wrong_tokens_rejected(self):
        for bad in ["Bearer to", "Bearer tok-123 extra", "bearer tok-123", "tok-123", ""]:
            status, _ = self._req(
                "POST", "/api/approvals", {"task_id": "t1"},
                {"Authorization": bad, "Content-Type": "application/json"},
            )
            self.assertEqual(status, 401, bad)
        self.assertEqual(self.desk.all(), [])

    def test_oversized_payload_rejected_with_413(self):
        status, body = self._req(
            "POST", "/api/approvals", b"",
            {**self._auth(), "Content-Length": str(MAX_BODY_BYTES + 1)},
        )
        self.assertEqual(status, 413)
        self.assertIn("too large", body["error"])
        self.assertEqual(self.desk.all(), [])

    def test_payload_at_limit_accepted(self):
        # JSON 总长恰好 <= 64KB（"a" * 60000 + 键与引号约 60012 字节）
        status, _ = self._req("POST", "/api/approvals", {"summary": "a" * 60000}, self._auth())
        self.assertEqual(status, 202)
        self.assertEqual(len(self.desk.all()), 1)

    def test_invalid_content_length_rejected_with_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/approvals")
        conn.putheader("Authorization", "Bearer tok-123")
        conn.putheader("Content-Length", "abc")
        conn.endheaders()
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"], "invalid Content-Length")

    def test_negative_content_length_rejected_with_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("POST", "/api/approvals")
        conn.putheader("Authorization", "Bearer tok-123")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.desk.all(), [])

    def test_unauthorized_checked_before_body(self):
        # 未授权时不读 body：直接 401，不会因超大 body 先回 413 暴露处理细节
        status, body = self._req(
            "POST", "/api/approvals", b"",
            {"Authorization": "Bearer wrong", "Content-Length": str(MAX_BODY_BYTES * 10)},
        )
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_non_object_json_treated_as_empty_dict(self):
        t = self.desk.create({"task_id": "t1"})
        status, body = self._req(
            "POST", f"/api/approvals/{t.id}/decision", b"[1,2,3]", self._auth()
        )
        self.assertEqual(status, 400)
        self.assertIn("approved", body["error"])
        self.assertEqual(t.status, "pending")

    def test_decision_still_works_after_hardening(self):
        t = self.desk.create({"task_id": "t1"})
        status, body = self._req(
            "POST", f"/api/approvals/{t.id}/decision",
            {"approved": True, "operator": "alice", "reason": "同意"}, self._auth(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "approved")
        self.assertEqual(body["operator"], "alice")


if __name__ == "__main__":
    unittest.main()
