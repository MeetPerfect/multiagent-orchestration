"""浏览器审批台页面：新增「最近已决」只读列表（转义、限量、新的在前）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import RECENT_DECIDED_LIMIT, ApprovalDesk, _render_page


class TestApprovalPageDecided(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()

    def _page(self) -> str:
        return _render_page(self.desk).decode("utf-8")

    def test_empty_state_shows_placeholder(self):
        page = self._page()
        self.assertIn("最近已决", page)
        self.assertIn("暂无已决工单", page)

    def test_approved_and_denied_rendered(self):
        a = self.desk.create({"kind": "exec", "summary": "删库"})
        b = self.desk.create({"kind": "exec", "summary": "重启"})
        self.desk.decide(a.id, approved=True, operator="alice", reason="确认过")
        self.desk.decide(b.id, approved=False, operator="bob", reason="太危险")
        page = self._page()
        self.assertNotIn("暂无已决工单", page)
        self.assertIn("批准", page)
        self.assertIn("拒绝", page)
        self.assertIn("alice", page)
        self.assertIn("确认过", page)
        self.assertIn("bob", page)
        self.assertIn("太危险", page)
        self.assertNotIn(a.id, page.split("<h2>最近已决</h2>")[0])  # 已决单不出现在待审批区

    def test_pending_still_has_buttons(self):
        self.desk.create({"kind": "exec", "summary": "待批"})
        page = self._page()
        self.assertIn("批准</button>", page)
        self.assertIn("拒绝</button>", page)

    def test_decided_fields_escaped(self):
        t = self.desk.create({"kind": "exec", "summary": "x"})
        self.desk.decide(
            t.id,
            approved=True,
            operator='<script>alert("op")</script>',
            reason='"><img src=x onerror=alert(1)>',
        )
        page = self._page()
        self.assertNotIn('<script>alert("op")', page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;alert", page)
        self.assertIn("&lt;img src=x", page)

    def test_limit_keeps_only_recent(self):
        ids = []
        for i in range(RECENT_DECIDED_LIMIT + 3):
            t = self.desk.create({"task_id": f"t{i}"})
            self.desk.decide(t.id, approved=True, operator=f"op{i}")
            t.decided_at = 1000.0 + i
            ids.append(t.id)
        page = self._page()
        decided_part = page.split("<h2>最近已决</h2>")[1]
        for recent in ids[3:]:
            self.assertIn(recent, decided_part)
        for old in ids[:3]:
            self.assertNotIn(old, decided_part)

    def test_newest_first_order(self):
        first = self.desk.create({"task_id": "old"})
        second = self.desk.create({"task_id": "new"})
        self.desk.decide(first.id, approved=True, operator="op-old")
        self.desk.decide(second.id, approved=True, operator="op-new")
        first.decided_at, second.decided_at = 100.0, 200.0
        decided_part = self._page().split("<h2>最近已决</h2>")[1]
        self.assertLess(decided_part.index(second.id), decided_part.index(first.id))


if __name__ == "__main__":
    unittest.main()