"""审批台重启恢复：从 JSONL 审计回放工单（created / decided），损坏审计 fail-closed。"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer


class TestApprovalDeskRestore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audit = Path(self.tmp.name) / "audit.jsonl"

    def test_restore_disabled_by_default(self):
        d1 = ApprovalDesk(audit_path=self.audit)
        d1.create({"task_id": "t1", "summary": "s1"})
        d2 = ApprovalDesk(audit_path=self.audit)
        self.assertEqual(d2.all(), [])

    def test_restore_pending_tickets(self):
        d1 = ApprovalDesk(audit_path=self.audit)
        a = d1.create({"task_id": "t1", "summary": "s1", "kind": "exec"})
        b = d1.create({"task_id": "t2", "summary": "s2"})
        d2 = ApprovalDesk(audit_path=self.audit, restore=True)
        got = {t.id: t for t in d2.all()}
        self.assertEqual(set(got), {a.id, b.id})
        self.assertEqual(got[a.id].status, "pending")
        self.assertEqual(got[a.id].request["summary"], "s1")
        self.assertEqual(got[b.id].request["task_id"], "t2")

    def test_restore_decided_states(self):
        d1 = ApprovalDesk(audit_path=self.audit)
        a = d1.create({"task_id": "t1"})
        b = d1.create({"task_id": "t2"})
        d1.decide(a.id, approved=True, operator="alice", reason="looks fine")
        d1.decide(b.id, approved=False, operator="bob", reason="too risky")
        d2 = ApprovalDesk(audit_path=self.audit, restore=True)
        ta, tb = d2.get(a.id), d2.get(b.id)
        assert ta is not None and tb is not None
        self.assertEqual((ta.status, ta.operator, ta.reason), ("approved", "alice", "looks fine"))
        self.assertEqual((tb.status, tb.operator, tb.reason), ("denied", "bob", "too risky"))
        self.assertIsNotNone(ta.decided_at)

    def test_decide_ignored_events_skipped(self):
        d1 = ApprovalDesk(audit_path=self.audit)
        a = d1.create({"task_id": "t1"})
        d1.decide(a.id, approved=True, operator="alice")
        d1.decide(a.id, approved=False, operator="mallory")  # decide_ignored
        d2 = ApprovalDesk(audit_path=self.audit, restore=True)
        t = d2.get(a.id)
        assert t is not None
        self.assertEqual(t.status, "approved")
        self.assertEqual(t.operator, "alice")

    def test_corrupt_audit_raises_value_error(self):
        self.audit.write_text('{"event":"created","ticket_id":"x"}\nnot-json\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            ApprovalDesk(audit_path=self.audit, restore=True)

    def test_missing_audit_file_restores_zero(self):
        d = ApprovalDesk(audit_path=self.audit, restore=True)
        self.assertEqual(d.all(), [])

    def test_no_audit_path_restore_returns_zero(self):
        self.assertEqual(ApprovalDesk().restore_from_audit(), 0)

    def test_events_without_matching_ticket_skipped(self):
        lines = [
            {"event": "decided", "ticket_id": "ghost", "status": "approved", "operator": "x"},
            {"event": "created", "created_at": 10.0},  # 没 ticket_id
            {"event": "weird", "ticket_id": "zz"},
            {"event": "created", "ticket_id": "ok1", "created_at": "bad-ts", "request": "not-dict"},
        ]
        self.audit.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        d = ApprovalDesk(audit_path=self.audit, restore=True)
        got = d.all()
        self.assertEqual([t.id for t in got], ["ok1"])
        self.assertEqual(got[0].request, {})
        self.assertEqual(got[0].created_at, 0.0)
        self.assertEqual(got[0].status, "pending")

    def test_restored_desk_serves_over_http_and_appends_audit(self):
        d1 = ApprovalDesk(audit_path=self.audit)
        a = d1.create({"task_id": "t1", "summary": "needs approval"})
        d2 = ApprovalDesk(audit_path=self.audit, restore=True)
        server = ApprovalDeskServer(d2)
        server.start()
        self.addCleanup(server.stop)
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", f"/api/approvals/{a.id}")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body["status"], "pending")
        self.assertEqual(body["request"]["summary"], "needs approval")
        # 恢复后的决定继续追加审计，下一个进程仍能回放出来
        d2.decide(a.id, approved=True, operator="carol")
        d3 = ApprovalDesk(audit_path=self.audit, restore=True)
        t = d3.get(a.id)
        assert t is not None
        self.assertEqual((t.status, t.operator), ("approved", "carol"))


if __name__ == "__main__":
    unittest.main()