"""审批台工单列表接口：GET /api/approvals 支持 status 过滤与 limit/offset 分页。"""

from __future__ import annotations

import http.client
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import MAX_LIST_LIMIT, ApprovalDesk, ApprovalDeskServer


class TestApprovalDeskListApi(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok-list")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def _req(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Authorization": "Bearer tok-list", "Content-Type": "application/json"}
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        conn.close()
        return status, (json.loads(data.decode("utf-8")) if data else {})

    def _seed(self, n: int) -> list[str]:
        ids = []
        for i in range(n):
            t = self.desk.create({"task_id": f"t{i}", "summary": f"s{i}"})
            t.created_at = 1000.0 + i
            ids.append(t.id)
        return ids

    def test_query_validation_in_desk(self):
        with self.assertRaises(ValueError):
            self.desk.query(status="bogus")
        with self.assertRaises(ValueError):
            self.desk.query(limit=-1)
        with self.assertRaises(ValueError):
            self.desk.query(offset=-1)

    def test_list_all_newest_first(self):
        ids = self._seed(3)
        status, body = self._req("GET", "/api/approvals")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 3)
        self.assertEqual([t["ticket_id"] for t in body["tickets"]], list(reversed(ids)))
        self.assertIsNone(body["limit"])
        self.assertEqual(body["offset"], 0)

    def test_list_filtered_by_status(self):
        ids = self._seed(3)
        self.desk.decide(ids[0], approved=True, operator="alice")
        self.desk.decide(ids[1], approved=False, operator="bob")
        status, body = self._req("GET", "/api/approvals?status=pending")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["tickets"][0]["ticket_id"], ids[2])
        status, body = self._req("GET", "/api/approvals?status=approved")
        self.assertEqual([t["ticket_id"] for t in body["tickets"]], [ids[0]])
        status, body = self._req("GET", "/api/approvals?status=denied")
        self.assertEqual([t["ticket_id"] for t in body["tickets"]], [ids[1]])

    def test_list_pagination_keeps_total(self):
        ids = self._seed(5)
        status, body = self._req("GET", "/api/approvals?limit=2&offset=1")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 5)
        self.assertEqual(body["limit"], 2)
        self.assertEqual(body["offset"], 1)
        self.assertEqual([t["ticket_id"] for t in body["tickets"]], [ids[3], ids[2]])

    def test_offset_past_end_returns_empty_with_total(self):
        self._seed(2)
        status, body = self._req("GET", "/api/approvals?offset=10")
        self.assertEqual(status, 200)
        self.assertEqual(body["tickets"], [])
        self.assertEqual(body["total"], 2)

    def test_limit_clamped_to_max(self):
        self._seed(2)
        status, body = self._req("GET", f"/api/approvals?limit={MAX_LIST_LIMIT + 100}")
        self.assertEqual(status, 200)
        self.assertEqual(body["limit"], MAX_LIST_LIMIT)
        self.assertEqual(len(body["tickets"]), 2)

    def test_invalid_status_returns_400(self):
        status, body = self._req("GET", "/api/approvals?status=bogus")
        self.assertEqual(status, 400)
        self.assertIn("invalid status", body["error"])

    def test_invalid_numbers_return_400(self):
        for q in ["limit=abc", "offset=abc", "limit=-1", "offset=-5"]:
            status, body = self._req("GET", f"/api/approvals?{q}")
            self.assertEqual(status, 400, q)
            self.assertIn("error", body)

    def test_unauthorized_list_returns_401(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/approvals")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp.status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_blank_query_params_are_ignored(self):
        ids = self._seed(2)
        status, body = self._req("GET", "/api/approvals?status=&limit=&offset=")
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 2)
        self.assertIsNone(body["limit"])
        self.assertEqual(len(body["tickets"]), 2)
        self.assertIn(ids[0], [t["ticket_id"] for t in body["tickets"]])


if __name__ == "__main__":
    unittest.main()