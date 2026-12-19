"""审批台审计 API：GET /api/audit 暴露 JSONL 审计事件，需 Bearer，坏日志 500 不崩。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer


def http_get(url: str, token: str | None = None) -> tuple[int, dict]:
    req = Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestAuditApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audit = Path(self.tmp.name) / "audit.jsonl"
        self.desk = ApprovalDesk(audit_path=self.audit)
        self.server = ApprovalDeskServer(self.desk, token="tok")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.base = f"http://127.0.0.1:{self.server.port}"

    def test_requires_auth(self):
        status, body = http_get(self.base + "/api/audit")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_returns_events_after_create_and_decide(self):
        t = self.desk.create({"task_id": "t1", "summary": "上线"})
        self.desk.decide(t.id, approved=True, operator="alice", reason="同意")
        status, body = http_get(self.base + "/api/audit", token="tok")
        self.assertEqual(status, 200)
        self.assertEqual([e["event"] for e in body["events"]], ["created", "decided"])
        self.assertEqual(body["events"][1]["operator"], "alice")

    def test_wrong_token_rejected(self):
        status, _ = http_get(self.base + "/api/audit", token="bad")
        self.assertEqual(status, 401)

    def test_approvals_route_not_confused(self):
        status, _ = http_get(self.base + "/api/approvals/nope", token="tok")
        self.assertEqual(status, 404)

    def test_no_audit_path_returns_empty_events(self):
        desk = ApprovalDesk()
        server = ApprovalDeskServer(desk)
        server.start()
        try:
            desk.create({"task_id": "t1"})
            status, body = http_get(f"http://127.0.0.1:{server.port}/api/audit")
            self.assertEqual(status, 200)
            self.assertEqual(body, {"events": []})
        finally:
            server.stop()

    def test_corrupted_audit_file_returns_500(self):
        with self.audit.open("a", encoding="utf-8") as fh:
            fh.write("not-json\n")
        status, body = http_get(self.base + "/api/audit", token="tok")
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "audit log corrupted")
        self.assertIn("第 1 行", body["detail"])

    def test_audit_events_empty_when_file_missing(self):
        self.assertEqual(self.desk.audit_events(), [])


if __name__ == "__main__":
    unittest.main()
