"""审批台审计日志：建单/决策/重复决策逐行落 JSONL，写失败 fail-closed。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, load_audit

REQ = {"task_id": "t1", "subtask_id": "s1", "kind": "draft", "summary": "改生产数据"}


class TestApprovalAudit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.audit = Path(self.tmp.name) / "audit" / "approvals.jsonl"

    def desk(self, **kw) -> ApprovalDesk:
        return ApprovalDesk(audit_path=kw.get("audit_path", self.audit))

    def test_no_audit_path_writes_nothing(self):
        d = ApprovalDesk()
        t = d.create(REQ)
        d.decide(t.id, approved=True)
        self.assertIsNone(d.audit_path)
        self.assertFalse(self.audit.exists())

    def test_create_writes_created_event(self):
        d = self.desk()
        t = d.create(REQ)
        rows = load_audit(self.audit)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["event"], "created")
        self.assertEqual(row["ticket_id"], t.id)
        self.assertEqual(row["request"], REQ)
        self.assertIn("created_at", row)
        self.assertIn("ts", row)
        # 父目录自动建
        self.assertTrue(self.audit.parent.is_dir())

    def test_approve_writes_decided_event(self):
        d = self.desk()
        t = d.create(REQ)
        d.decide(t.id, approved=True, operator="alice", reason="同意上线")
        rows = load_audit(self.audit)
        self.assertEqual([r["event"] for r in rows], ["created", "decided"])
        dec = rows[1]
        self.assertEqual(dec["ticket_id"], t.id)
        self.assertEqual(dec["status"], "approved")
        self.assertEqual(dec["operator"], "alice")
        self.assertEqual(dec["reason"], "同意上线")
        self.assertEqual(dec["decided_at"], t.decided_at)

    def test_deny_defaults(self):
        d = self.desk()
        t = d.create(REQ)
        d.decide(t.id, approved=False)
        dec = load_audit(self.audit)[-1]
        self.assertEqual(dec["status"], "denied")
        self.assertEqual(dec["operator"], "unknown")
        self.assertEqual(dec["reason"], "拒绝")

    def test_chinese_is_readable_in_file(self):
        d = self.desk()
        t = d.create(REQ)
        d.decide(t.id, approved=True, operator="张三", reason="同意")
        raw = self.audit.read_text(encoding="utf-8")
        self.assertIn("张三", raw)
        self.assertIn("改生产数据", raw)

    def test_repeat_decision_ignored_and_audited(self):
        d = self.desk()
        t = d.create(REQ)
        d.decide(t.id, approved=True, operator="alice")
        again = d.decide(t.id, approved=False, operator="bob", reason="反悔")
        self.assertEqual(again.status, "approved")
        self.assertEqual(again.operator, "alice")
        rows = load_audit(self.audit)
        self.assertEqual([r["event"] for r in rows], ["created", "decided", "decide_ignored"])
        ign = rows[2]
        self.assertEqual(ign["attempted_status"], "denied")
        self.assertEqual(ign["operator"], "bob")
        self.assertEqual(ign["current_status"], "approved")

    def test_decide_unknown_ticket_returns_none_and_no_audit(self):
        d = self.desk()
        self.assertIsNone(d.decide("nope", approved=True))
        self.assertEqual(load_audit(self.audit), [])

    def test_load_audit_missing_file_and_blank_lines(self):
        self.assertEqual(load_audit(self.audit), [])
        self.audit.parent.mkdir(parents=True)
        self.audit.write_text("\n\n", encoding="utf-8")
        self.assertEqual(load_audit(self.audit), [])

    def test_load_audit_bad_line_raises_with_lineno(self):
        self.audit.parent.mkdir(parents=True)
        self.audit.write_text('{"event":"created"}\nnot-json\n', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            load_audit(self.audit)
        self.assertIn("第 2 行", str(ctx.exception))

    def test_load_audit_non_object_line_raises(self):
        self.audit.parent.mkdir(parents=True)
        self.audit.write_text("[1,2,3]\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_audit(self.audit)

    def test_audit_write_failure_fails_closed_on_create(self):
        d = ApprovalDesk(audit_path=Path(self.tmp.name))  # 路径是目录 → open 失败
        with self.assertRaises(OSError):
            d.create(REQ)
        self.assertEqual(d.all(), [])

    def test_audit_write_failure_fails_closed_on_decide(self):
        d = self.desk()
        t = d.create(REQ)
        # 把审计路径换成目录，模拟磁盘/权限故障
        d.audit_path = Path(self.tmp.name)
        with self.assertRaises(OSError):
            d.decide(t.id, approved=True, operator="alice")
        self.assertEqual(t.status, "pending")
        self.assertIsNone(t.decided_at)
        self.assertEqual(len(d.pending()), 1)

    def test_concurrent_decide_only_one_wins(self):
        d = self.desk()
        t = d.create(REQ)
        barrier = threading.Barrier(2)
        results = []

        def go(approved: bool, op: str) -> None:
            barrier.wait()
            results.append(d.decide(t.id, approved=approved, operator=op))

        threads = [
            threading.Thread(target=go, args=(True, "alice")),
            threading.Thread(target=go, args=(False, "bob")),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        rows = load_audit(self.audit)
        decided = [r for r in rows if r["event"] == "decided"]
        ignored = [r for r in rows if r["event"] == "decide_ignored"]
        self.assertEqual(len(decided), 1)
        self.assertEqual(len(ignored), 1)
        self.assertEqual(t.status, decided[0]["status"])

    def test_jsonl_lines_are_valid_json(self):
        d = self.desk()
        t = d.create(REQ)
        d.decide(t.id, approved=True, operator="a\nb", reason='引号"测试')
        for line in self.audit.read_text(encoding="utf-8").splitlines():
            json.loads(line)


if __name__ == "__main__":
    unittest.main()
