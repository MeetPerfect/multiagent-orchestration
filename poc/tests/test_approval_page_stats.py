"""审批台页面头部：展示待审批 / 共 / 已批准 / 已拒绝 四个计数。"""

from __future__ import annotations

import http.client
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer


class TestApprovalPageStats(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok-page")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def _page(self) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        self.assertEqual(resp.status, 200)
        return body

    def test_empty_page_shows_zero_counts(self):
        page = self._page()
        self.assertIn("待审批 0 张 · 共 0 张 · 已批准 0 张 · 已拒绝 0 张", page)

    def test_page_counts_by_status(self):
        a = self.desk.create({"task_id": "ta", "summary": "sa"}).id
        b = self.desk.create({"task_id": "tb", "summary": "sb"}).id
        self.desk.create({"task_id": "tc", "summary": "sc"})
        self.desk.decide(a, approved=True, operator="alice")
        self.desk.decide(b, approved=False, operator="bob")
        page = self._page()
        self.assertIn("待审批 1 张 · 共 3 张 · 已批准 1 张 · 已拒绝 1 张", page)

    def test_page_counts_update_after_decide(self):
        t = self.desk.create({"task_id": "ta", "summary": "sa"}).id
        self.assertIn("待审批 1 张 · 共 1 张 · 已批准 0 张 · 已拒绝 0 张", self._page())
        self.desk.decide(t, approved=True, operator="alice")
        self.assertIn("待审批 0 张 · 共 1 张 · 已批准 1 张 · 已拒绝 0 张", self._page())


if __name__ == "__main__":
    unittest.main()