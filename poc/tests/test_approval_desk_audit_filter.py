"""审计查询过滤：GET /api/audit?event=&ticket_id=&limit=（及 ApprovalDesk.audit_events 过滤参数）。"""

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


def http_get(url: str, token: str = "tok") -> tuple[int, dict]:
    req = Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestAuditFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audit = Path(self.tmp.name) / "audit.jsonl"
        self.desk = ApprovalDesk(audit_path=self.audit)
        self.t1 = self.desk.create({"task_id": "a"})
        self.t2 = self.desk.create({"task_id": "b"})
        self.desk.decide(self.t1.id, approved=True, operator="alice")
        self.desk.decide(self.t1.id, approved=False, operator="mallory")  # decide_ignored
        self.server = ApprovalDeskServer(self.desk, token="tok")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.base = f"http://127.0.0.1:{self.server.port}"

    def test_filter_by_event(self):
        status, body = http_get(self.base + "/api/audit?event=decided")
        self.assertEqual(status, 200)
        self.assertEqual([e["event"] for e in body["events"]], ["decided"])
        status, body = http_get(self.base + "/api/audit?event=decide_ignored")
        self.assertEqual(status, 200)
        self.assertEqual([e["event"] for e in body["events"]], ["decide_ignored"])

    def test_filter_by_ticket_id(self):
        status, body = http_get(self.base + f"/api/audit?ticket_id={self.t1.id}")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 3)
        self.assertTrue(all(e["ticket_id"] == self.t1.id for e in body["events"]))
        status, body = http_get(self.base + f"/api/audit?ticket_id={self.t2.id}")
        self.assertEqual(status, 200)
        self.assertEqual([e["event"] for e in body["events"]], ["created"])

    def test_combined_filters(self):
        q = f"/api/audit?event=created&ticket_id={self.t1.id}"
        status, body = http_get(self.base + q)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 1)
        self.assertEqual(body["events"][0]["ticket_id"], self.t1.id)

    def test_limit_returns_most_recent(self):
        status, body = http_get(self.base + "/api/audit?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 2)
        # 最近两条：t1 的 decided 与 decide_ignored
        self.assertEqual(body["events"][-1]["event"], "decide_ignored")
        self.assertEqual(body["events"][0]["event"], "decided")

    def test_limit_zero_returns_empty(self):
        status, body = http_get(self.base + "/api/audit?limit=0")
        self.assertEqual(status, 200)
        self.assertEqual(body["events"], [])

    def test_invalid_limit_returns_400(self):
        for q in ["limit=abc", "limit=-1", "limit=1.5"]:
            status, body = http_get(self.base + f"/api/audit?{q}")
            self.assertEqual(status, 400, q)
            self.assertIn("limit", body["error"])

    def test_blank_params_ignored(self):
        status, body = http_get(self.base + "/api/audit?event=&ticket_id=&limit=")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 4)

    def test_unknown_event_name_returns_empty(self):
        status, body = http_get(self.base + "/api/audit?event=nope")
        self.assertEqual(status, 200)
        self.assertEqual(body["events"], [])

    def test_desk_level_filter_and_validation(self):
        self.assertEqual(len(self.desk.audit_events(event="decided")), 1)
        self.assertEqual(len(self.desk.audit_events(ticket_id=self.t2.id)), 1)
        self.assertEqual(self.desk.audit_events(limit=1)[-1]["event"], "decide_ignored")
        with self.assertRaises(ValueError):
            self.desk.audit_events(limit=-1)


if __name__ == "__main__":
    unittest.main()