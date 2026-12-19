"""审批闸门走真实 HTTP：blocking / poll 两种契约 + fail-closed 边界。

所有用例都起真实 TCP 端口，不用 mock 的 transport —— 这条链的价值就在于
"orchestrator → HTTP → 审批人 → HTTP → orchestrator" 能通，替身测不出
Content-Length、状态码、header 这些真正会出问题的地方。
"""

from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.approval import ApprovalRequest, RecordingGate, request_approval
from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer, Ticket
from orchestra.approval_webhook import WebhookApprovalGate
from orchestra.budget import BudgetLimits
from orchestra.idempotency import NullResultStore
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig


def a_request() -> ApprovalRequest:
    return ApprovalRequest("t1", "w1", "draft", "worker", "写生产库")


class _ActionServer:
    """一次性 blocking webhook：按预设状态码/响应体回话，并记下收到的请求。"""

    def __init__(self, status: int = 200, body: str = '{"approved": true}') -> None:
        self.status = status
        self.body = body.encode("utf-8")
        self.seen: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                outer.seen.append({"headers": dict(self.headers), "body": raw})
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *args: object) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02), daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/approval"

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class CountingAgent(FakeAgent):
    calls = 0

    async def run(self, subtask, budget):  # type: ignore[override]
        type(self).calls += 1
        return await super().run(subtask, budget)


def risky_subtask() -> Subtask:
    return Subtask(
        id="w1",
        kind=SubtaskKind.DRAFT,
        input="写生产库",
        role="worker",
        requires_approval=True,
    )


def make_orch(gate) -> Orchestrator:
    CountingAgent.calls = 0
    return Orchestrator(
        {"worker": CountingAgent()},
        NullResultStore(),
        OrchestratorConfig(
            limits=BudgetLimits(tokens=5_000, seconds=2.0),
            approval_timeout_s=2.0,
        ),
        gate=gate,
    )


class TestBlockingMode(unittest.IsolatedAsyncioTestCase):
    async def test_approve_over_real_http(self):
        with _ActionServer(200, '{"approved": true, "operator": "alice", "reason": "同意"}') as srv:
            gate = WebhookApprovalGate(srv.url, token="s3cret")
            decision = await gate.request(a_request())

        self.assertTrue(decision.approved)
        self.assertEqual(decision.operator, "alice")
        self.assertEqual(decision.reason, "同意")
        # 请求侧：带了 token，body 是审批单的完整字段（审批人要看得到批什么）
        sent = srv.seen[0]
        self.assertEqual(sent["headers"]["Authorization"], "Bearer s3cret")
        payload = json.loads(sent["body"])
        self.assertEqual(payload["task_id"], "t1")
        self.assertEqual(payload["subtask_id"], "w1")
        self.assertIn("写生产库", payload["summary"])

    async def test_deny_over_real_http(self):
        with _ActionServer(200, '{"approved": false, "operator": "bob", "reason": "风险太高"}') as srv:
            decision = await WebhookApprovalGate(srv.url).request(a_request())
        self.assertFalse(decision.approved)
        self.assertEqual(decision.operator, "bob")

    async def test_http_500_fails_closed(self):
        with _ActionServer(500, '{"error": "boom"}') as srv:
            decision = await request_approval(WebhookApprovalGate(srv.url), a_request())
        self.assertFalse(decision.approved)
        self.assertIn("500", decision.reason)

    async def test_garbage_body_fails_closed(self):
        with _ActionServer(200, "not json at all") as srv:
            decision = await request_approval(WebhookApprovalGate(srv.url), a_request())
        self.assertFalse(decision.approved)

    async def test_missing_approved_field_fails_closed(self):
        # 返回 200 + {"ok": true} 这种含糊响应时必须拒绝，不能猜成批准
        with _ActionServer(200, '{"ok": true}') as srv:
            decision = await request_approval(WebhookApprovalGate(srv.url), a_request())
        self.assertFalse(decision.approved)
        self.assertIn("approved", decision.reason)

    async def test_string_true_is_not_approved(self):
        # 类型不对不放过：必须是布尔 true
        with _ActionServer(200, '{"approved": "true"}') as srv:
            decision = await request_approval(WebhookApprovalGate(srv.url), a_request())
        self.assertFalse(decision.approved)

    async def test_unreachable_endpoint_fails_closed(self):
        # 端口上没服务：连接被拒 → request_approval 统一兜成拒绝
        gate = WebhookApprovalGate("http://127.0.0.1:9/api/approvals", timeout_s=1.0)
        decision = await request_approval(gate, a_request())
        self.assertFalse(decision.approved)
        self.assertIn("审批异常", decision.reason)


class TestPollMode(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk, token="tok")
        self.server.start()
        self.gate = WebhookApprovalGate(
            self.server.approval_url, mode="poll", token="tok", poll_interval_s=0.02, timeout_s=5
        )

    async def asyncTearDown(self):
        self.server.stop()

    def _decide_later(self, approved: bool, delay: float = 0.08) -> None:
        def worker() -> None:
            deadline = time.time() + 3
            while time.time() < deadline:
                pend = self.desk.pending()
                if pend:
                    time.sleep(delay)
                    self.desk.decide(
                        pend[0].id, approved=approved, operator="carol", reason="看过了"
                    )
                    return
                time.sleep(0.01)

        threading.Thread(target=worker, daemon=True).start()

    async def test_poll_gets_approved(self):
        self._decide_later(True)
        decision = await request_approval(self.gate, a_request(), timeout_s=3.0)
        self.assertTrue(decision.approved)
        self.assertEqual(decision.operator, "carol")
        # 工单里存的确实是这张单子
        t = self.desk.all()[0]
        self.assertEqual(t.request["task_id"], "t1")

    async def test_poll_gets_denied(self):
        self._decide_later(False)
        decision = await request_approval(self.gate, a_request(), timeout_s=3.0)
        self.assertFalse(decision.approved)
        self.assertEqual(decision.operator, "carol")

    async def test_poll_timeout_fails_closed(self):
        # 没人审批：request_approval 的 wait_for 超时 → 拒绝
        decision = await request_approval(self.gate, a_request(), timeout_s=0.2)
        self.assertFalse(decision.approved)
        self.assertIn("超时", decision.reason)

    async def test_wrong_token_fails_closed(self):
        bad = WebhookApprovalGate(self.server.approval_url, mode="poll", token="wrong")
        decision = await request_approval(bad, a_request())
        self.assertFalse(decision.approved)
        self.assertIn("401", decision.reason)

    async def test_decided_ticket_cannot_be_flipped(self):
        t = self.desk.create({"task_id": "t", "subtask_id": "s"})
        self.desk.decide(t.id, approved=True, operator="a")
        self.desk.decide(t.id, approved=False, operator="b")
        self.assertEqual(self.desk.get(t.id).status, "approved")
        self.assertEqual(self.desk.get(t.id).operator, "a")


class TestEndToEndThroughOrchestrator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk)
        self.server.start()
        self.gate = WebhookApprovalGate(
            self.server.approval_url, mode="poll", poll_interval_s=0.02, timeout_s=5
        )

    async def asyncTearDown(self):
        self.server.stop()

    def _decide_later(self, approved: bool) -> None:
        def worker() -> None:
            deadline = time.time() + 3
            while time.time() < deadline:
                pend = self.desk.pending()
                if pend:
                    time.sleep(0.03)
                    self.desk.decide(pend[0].id, approved=approved, operator="ops")
                    return
                time.sleep(0.01)

        threading.Thread(target=worker, daemon=True).start()

    async def test_approved_subtask_executes(self):
        self._decide_later(True)
        orch = make_orch(RecordingGate(self.gate))
        run = await orch.run("t1", [risky_subtask()])
        self.assertEqual(run.status, Status.OK)
        self.assertEqual(CountingAgent.calls, 1)

    async def test_denied_subtask_never_calls_agent(self):
        self._decide_later(False)
        orch = make_orch(RecordingGate(self.gate))
        run = await orch.run("t1", [risky_subtask()])
        self.assertEqual(run.status, Status.FAILED)
        self.assertEqual(run.results[0].error_code, "APPROVAL_DENIED")
        self.assertEqual(CountingAgent.calls, 0)

    async def test_nobody_answers_times_out_and_does_not_execute(self):
        orch = make_orch(RecordingGate(self.gate))
        orch.config.approval_timeout_s = 0.2
        run = await orch.run("t1", [risky_subtask()])
        self.assertEqual(run.status, Status.FAILED)
        self.assertEqual(run.results[0].error_code, "APPROVAL_DENIED")
        self.assertEqual(CountingAgent.calls, 0)


class _ButtonParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.onclicks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "button":
            for k, v in attrs:
                if k == "onclick" and v:
                    self.onclicks.append(v)


class TestDeskPage(unittest.TestCase):
    def setUp(self):
        self.desk = ApprovalDesk()
        self.server = ApprovalDeskServer(self.desk)
        self.server.start()
        self.base = self.server.approval_url.rsplit("/api/", 1)[0]

    def tearDown(self):
        self.server.stop()

    def test_page_sets_security_headers(self):
        t = self.desk.create({"task_id": "t1", "subtask_id": "s1", "kind": "write", "summary": "改配置"})
        with urlopen(self.base + "/") as resp:
            headers = resp.headers
            body = resp.read().decode("utf-8")
        self.assertIn("Content-Security-Policy", headers)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn(t.id, body)

    def test_json_api_has_nosniff(self):
        t = self.desk.create({"task_id": "t1", "subtask_id": "s1"})
        with urlopen(self.server.approval_url + "/" + t.id) as resp:
            self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
            self.assertNotIn("Content-Security-Policy", resp.headers)

    def test_button_onclick_is_valid_js_after_html_unescape(self):
        # 之前 onclick="decide({json.dumps(id)}, true)" 没转义引号，属性被截断、按钮点了没反应
        self.desk.create({"task_id": "t1", "subtask_id": "s1", "kind": "write", "summary": "改配置"})
        with urlopen(self.base + "/") as resp:
            page = resp.read().decode("utf-8")
        parser = _ButtonParser()
        parser.feed(page)
        self.assertEqual(len(parser.onclicks), 2)
        for onclick in parser.onclicks:
            self.assertTrue(onclick.startswith("decide("), onclick)
            self.assertTrue(onclick.endswith((", true)", ", false)")), onclick)
            # decide("id", true) 里的参数能被 eval 成合法的 JS 字符串字面量
            suffix = ", true)" if onclick.endswith(", true)") else ", false)"
            literal = onclick[len("decide(") : -len(suffix)]
            self.assertEqual(len(json.loads(literal)), 12)

    def test_model_summary_html_is_escaped(self):
        self.desk.create(
            {"task_id": "t1", "subtask_id": "s1", "kind": "write", "summary": "<img src=x onerror=alert(1)>"}
        )
        with urlopen(self.base + "/") as resp:
            page = resp.read().decode("utf-8")
        self.assertNotIn("<img", page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)

    def test_hostile_ticket_id_cannot_break_out_of_attribute(self):
        bad_id = 'x" onclick="alert(1)'
        self.desk._tickets[bad_id] = Ticket(id=bad_id, request={"task_id": "t", "subtask_id": "s"})
        with urlopen(self.base + "/") as resp:
            page = resp.read().decode("utf-8")
        parser = _ButtonParser()
        parser.feed(page)
        # 攻击串只出现在 onclick 的 JS 字符串字面量里，不会产生新的 onclick 属性
        self.assertEqual(len(parser.onclicks), 2)
        for onclick in parser.onclicks:
            self.assertTrue(onclick.startswith("decide("))
            self.assertIn("alert(1)", onclick)  # 只是字符串内容，不是可执行语句


if __name__ == "__main__":
    unittest.main()
