"""审批台统计：ApprovalDesk.stats() 与 GET /api/stats（按状态计数）。"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer


class TestApprovalDeskStats(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok-stats")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def _req(self, path: str, token: str | None = "tok-stats"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        conn.close()
        return status, (json.loads(data.decode("utf-8")) if data else {})

    def _seed(self) -> tuple[str, str, str]:
        a = self.desk.create({"task_id": "ta", "summary": "sa"}).id
        b = self.desk.create({"task_id": "tb", "summary": "sb"}).id
        c = self.desk.create({"task_id": "tc", "summary": "sc"}).id
        self.desk.decide(a, approved=True, operator="alice")
        self.desk.decide(b, approved=False, operator="bob")
        return a, b, c

    def test_empty_desk_zeros(self):
        self.assertEqual(
            self.desk.stats(), {"total": 0, "pending": 0, "approved": 0, "denied": 0}
        )

    def test_counts_by_status(self):
        self._seed()
        self.assertEqual(
            self.desk.stats(), {"total": 3, "pending": 1, "approved": 1, "denied": 1}
        )

    def test_stats_consistent_with_query_totals(self):
        self._seed()
        stats = self.desk.stats()
        for status in ("pending", "approved", "denied"):
            _, total = self.desk.query(status=status)
            self.assertEqual(stats[status], total)
        self.assertEqual(stats["total"], stats["pending"] + stats["approved"] + stats["denied"])

    def test_http_stats_requires_auth(self):
        status, body = self._req("/api/stats", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(body.get("error"), "unauthorized")

    def test_http_stats_returns_counts(self):
        self._seed()
        status, body = self._req("/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"total": 3, "pending": 1, "approved": 1, "denied": 1})

    def test_http_stats_empty(self):
        status, body = self._req("/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"total": 0, "pending": 0, "approved": 0, "denied": 0})

    def test_stats_after_restore_from_audit(self):
        with tempfile.TemporaryDirectory() as td:
            audit = Path(td) / "audit.jsonl"
            desk = ApprovalDesk(audit_path=audit)
            a = desk.create({"task_id": "ta", "summary": "sa"}).id
            b = desk.create({"task_id": "tb", "summary": "sb"}).id
            desk.decide(a, approved=True, operator="alice")
            restored = ApprovalDesk(audit_path=audit, restore=True)
            self.assertEqual(
                restored.stats(), {"total": 2, "pending": 1, "approved": 1, "denied": 0}
            )
            self.assertIsNotNone(restored.get(b))


if __name__ == "__main__":
    unittest.main()