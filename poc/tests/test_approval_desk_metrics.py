"""审批台 /metrics：Prometheus 文本暴露工单数（ApprovalDesk.metrics_text 与 GET /metrics）。"""

from __future__ import annotations

import http.client
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer

SAMPLE = re.compile(r'^approval_tickets\{status="(pending|approved|denied)"\} (\d+)$')


class TestApprovalDeskMetrics(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok-metrics")
        self.server.start()
        self.addCleanup(self.server.stop)
        self.port = self.server.port

    def _get(self, path: str, token: str | None = "tok-metrics"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        status, ctype = resp.status, resp.getheader("Content-Type", "")
        conn.close()
        return status, ctype, data.decode("utf-8")

    def _seed(self) -> None:
        a = self.desk.create({"task_id": "ta", "summary": "sa"}).id
        b = self.desk.create({"task_id": "tb", "summary": "sb"}).id
        c = self.desk.create({"task_id": "tc", "summary": "sc"}).id
        self.desk.create({"task_id": "td", "summary": "sd"})
        self.desk.decide(a, approved=True, operator="alice")
        self.desk.decide(b, approved=False, operator="bob")
        self.desk.decide(c, approved=True, operator="carol")

    @staticmethod
    def _values(text: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for line in text.splitlines():
            if not line or line.startswith("#"):
                continue
            m = SAMPLE.match(line)
            assert m, f"非法样本行: {line!r}"
            out[m.group(1)] = int(m.group(2))
        return out

    def test_metrics_text_empty_desk_zeros(self):
        text = self.desk.metrics_text()
        self.assertTrue(text.endswith("\n"))
        self.assertIn("# TYPE approval_tickets gauge", text)
        self.assertEqual(self._values(text), {"pending": 0, "approved": 0, "denied": 0})

    def test_metrics_text_counts_follow_stats(self):
        self._seed()
        text = self.desk.metrics_text()
        self.assertEqual(self._values(text), {"pending": 1, "approved": 2, "denied": 1})
        self.assertEqual(self._values(text)["pending"], self.desk.stats()["pending"])

    def test_metrics_text_only_one_help_and_type(self):
        self._seed()
        lines = self.desk.metrics_text().splitlines()
        self.assertEqual(sum(1 for x in lines if x.startswith("# HELP ")), 1)
        self.assertEqual(sum(1 for x in lines if x.startswith("# TYPE ")), 1)
        self.assertEqual(len([x for x in lines if x and not x.startswith("#")]), 3)

    def test_http_metrics_requires_auth(self):
        status, _, text = self._get("/metrics", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(text), {"error": "unauthorized"})

    def test_http_metrics_wrong_token_rejected(self):
        status, _, _ = self._get("/metrics", token="wrong")
        self.assertEqual(status, 401)

    def test_http_metrics_returns_prometheus_text(self):
        self._seed()
        status, ctype, text = self._get("/metrics")
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/plain; version=0.0.4"))
        self.assertEqual(self._values(text), {"pending": 1, "approved": 2, "denied": 1})

    def test_http_metrics_open_when_no_token_configured(self):
        server = ApprovalDeskServer(self.desk)
        server.start()
        self.addCleanup(server.stop)
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("GET", "/metrics")
        resp = conn.getresponse()
        text = resp.read().decode("utf-8")
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(self._values(text), {"pending": 0, "approved": 0, "denied": 0})

    def test_http_metrics_reflects_new_decision(self):
        tid = self.desk.create({"task_id": "t1", "summary": "s1"}).id
        _, _, before = self._get("/metrics")
        self.assertEqual(self._values(before), {"pending": 1, "approved": 0, "denied": 0})
        self.desk.decide(tid, approved=True, operator="alice")
        _, _, after = self._get("/metrics")
        self.assertEqual(self._values(after), {"pending": 0, "approved": 1, "denied": 0})


if __name__ == "__main__":
    unittest.main()
