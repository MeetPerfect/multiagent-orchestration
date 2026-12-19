"""本地审批台：一个能被 WebhookApprovalGate 真实调用的最小 HTTP 服务。

它扮演"审批系统"那一侧——IM 机器人、工单系统、浏览器里点批准，最终都等价于
给某张审批单写一个 decision。把这条路走通，是为了让"审批闸门"不再只有
测试替身：从 orchestrator → HTTP → 审批人 → HTTP → orchestrator 整条链能跑。

接口（与 approval_webhook.py 的 poll 契约对应）：

    POST /api/approvals                 提交审批单 -> 202 {"ticket_id", "status": "pending"}
    GET  /api/approvals/<id>            查工单     -> 200 {"ticket_id", "status", "reason", "operator"}
    POST /api/approvals/<id>/decision   人工决定   -> 200 ticket
    GET  /                              浏览器审批台（pending 列表 + 批准/拒绝按钮）

可选 bearer 校验：传了 token 时，三个 /api/ 端点都要求 `Authorization: Bearer <token>`；
审批台页面 GET / 不校验（人直接点开）。
"""

from __future__ import annotations

import html
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self
from urllib.parse import urlparse

VALID_STATUSES = ("pending", "approved", "denied")


@dataclass
class Ticket:
    id: str
    request: dict[str, Any]
    status: str = "pending"
    reason: str = ""
    operator: str = ""
    created_at: float = field(default_factory=time.time)
    decided_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.id,
            "status": self.status,
            "reason": self.reason,
            "operator": self.operator,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "request": self.request,
        }


class ApprovalDesk:
    """内存里的审批单账本。线程安全：HTTP 线程与调用方线程都会读写。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tickets: dict[str, Ticket] = {}
        self._decided = threading.Condition(self._lock)

    def create(self, request: dict[str, Any]) -> Ticket:
        with self._lock:
            ticket = Ticket(id=uuid.uuid4().hex[:12], request=dict(request or {}))
            self._tickets[ticket.id] = ticket
            return ticket

    def get(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            return self._tickets.get(ticket_id)

    def decide(
        self, ticket_id: str, *, approved: bool, operator: str = "", reason: str = ""
    ) -> Ticket | None:
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None:
                return None
            if ticket.status != "pending":
                # 已决的单子不允许翻案：重复决定一律拒绝，避免"先批后拒"把审计搞乱
                return ticket
            ticket.status = "approved" if approved else "denied"
            ticket.operator = operator or "unknown"
            ticket.reason = reason or ("同意" if approved else "拒绝")
            ticket.decided_at = time.time()
            self._decided.notify_all()
            return ticket

    def pending(self) -> list[Ticket]:
        with self._lock:
            return [t for t in self._tickets.values() if t.status == "pending"]

    def all(self) -> list[Ticket]:
        with self._lock:
            return list(self._tickets.values())

    def wait_until_decided(self, ticket_id: str, timeout_s: float | None = None) -> Ticket | None:
        """阻塞直到工单被决定（demo/测试用）。超时返回当前状态。"""
        with self._decided:
            self._decided.wait_for(
                lambda: ticket_id not in self._tickets
                or self._tickets[ticket_id].status != "pending",
                timeout=timeout_s,
            )
            return self._tickets.get(ticket_id)


_PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><title>审批台 · Estuary</title>
<style>
 body {{ font-family: -apple-system, "PingFang SC", sans-serif; background:#f6f7f9; margin:0; padding:28px; }}
 h1 {{ font-size:20px; }} .meta {{ color:#6b7280; font-size:13px; margin-bottom:18px; }}
 .ticket {{ background:#fff; border:1px solid #e5e7eb; border-radius:10px; padding:14px 16px; margin-bottom:12px; }}
 .tid {{ font-size:12px; color:#6b7280; font-family: ui-monospace, Menlo, monospace; }}
 .title {{ font-weight:600; margin:4px 0 8px; }}
 button {{ padding:6px 14px; border-radius:6px; border:1px solid #d1d5db; background:#fff; cursor:pointer; }}
 button.ok {{ background:#2563eb; color:#fff; border-color:#2563eb; }}
 .empty {{ color:#6b7280; }}
</style>
<h1>审批台</h1>
<div class="meta">待审批 {pending} 张 · 共 {total} 张</div>
{body}
<script>
async function decide(id, approved) {{
  await fetch('/api/approvals/' + id + '/decision', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{approved: approved, operator: '浏览器审批人',
                          reason: approved ? '同意' : '拒绝'}})
  }});
  location.reload();
}}
</script>
</html>"""


def _attr(value: str) -> str:
    """把 JS 字面量安全放进双引号 HTML 属性：``"`` → ``&quot;``，解析回来仍是合法 JS 字符串。

    原先把 ``json.dumps(t.id)`` 直接嵌进 ``onclick="decide(...)"`` 里——JSON 自带双引号
    会把属性提前截断（``onclick="decide("``），按钮点了没反应。
    """
    return html.escape(value, quote=True)


def _render_page(desk: ApprovalDesk) -> bytes:
    tickets = desk.all()
    pend = [t for t in tickets if t.status == "pending"]
    if not pend:
        body = '<div class="ticket empty">没有待审批的单子。</div>'
    else:
        rows = []
        for t in pend:
            r = t.request
            title = f"{html.escape(str(r.get('kind', '')))} · {html.escape(str(r.get('summary', '')))}"
            rows.append(
                '<div class="ticket">'
                f'<div class="tid">#{html.escape(t.id)} · task={html.escape(str(r.get("task_id", "")))}'
                f' · subtask={html.escape(str(r.get("subtask_id", "")))}</div>'
                f'<div class="title">{title}</div>'
                f'<button class="ok" onclick="decide({_attr(json.dumps(t.id))}, true)">批准</button> '
                f'<button onclick="decide({_attr(json.dumps(t.id))}, false)">拒绝</button>'
                "</div>"
            )
        body = "\n".join(rows)
    page = _PAGE.format(pending=len(pend), total=len(tickets), body=body)
    return page.encode("utf-8")


def make_handler(desk: ApprovalDesk, token: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # 别把测试输出刷满
            return

        # -- 辅助 -----------------------------------------------------
        def _send(self, status: int, payload: Any, ctype: str = "application/json") -> None:
            body = (
                json.dumps(payload, ensure_ascii=False).encode("utf-8")
                if ctype == "application/json"
                else payload
            )
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if ctype.startswith("text/html"):
                # 页面内联了 <script>/<style>：只放行内联，禁止把审批台嵌进第三方 iframe
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                    "connect-src 'self'; frame-ancestors 'none'",
                )
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not token:
                return True
            return self.headers.get("Authorization", "") == f"Bearer {token}"

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                data = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                data = {}
            return data if isinstance(data, dict) else {}

        # -- 路由 -----------------------------------------------------
        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/":
                self._send(200, _render_page(desk), "text/html; charset=utf-8")
                return

            parts = [p for p in path.split("/") if p]
            # /api/approvals/<id>
            if len(parts) == 3 and parts[:2] == ["api", "approvals"]:
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                ticket = desk.get(parts[2])
                if ticket is None:
                    self._send(404, {"error": "ticket not found"})
                else:
                    self._send(200, ticket.to_dict())
                return

            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            parts = [p for p in path.split("/") if p]

            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return

            # /api/approvals
            if parts == ["api", "approvals"]:
                req = self._read_json()
                ticket = desk.create(req)
                self._send(202, {"ticket_id": ticket.id, "status": ticket.status})
                return

            # /api/approvals/<id>/decision
            if len(parts) == 4 and parts[:2] == ["api", "approvals"] and parts[3] == "decision":
                ticket = desk.get(parts[2])
                if ticket is None:
                    self._send(404, {"error": "ticket not found"})
                    return
                body = self._read_json()
                if not isinstance(body.get("approved"), bool):
                    self._send(400, {"error": "approved 必须是布尔值"})
                    return
                decided = desk.decide(
                    parts[2],
                    approved=body["approved"],
                    operator=str(body.get("operator") or ""),
                    reason=str(body.get("reason") or ""),
                )
                self._send(200, decided.to_dict() if decided else {})
                return

            self._send(404, {"error": "not found"})

    return Handler


class ApprovalDeskServer:
    """把 ApprovalDesk 挂到一个本地 HTTP 端口上（后台线程跑，测试/演示用）。"""

    def __init__(
        self, desk: ApprovalDesk | None = None, host: str = "127.0.0.1", port: int = 0, token: str | None = None
    ) -> None:
        self.desk = desk or ApprovalDesk()
        self.host = host
        self.token = token
        self._server = ThreadingHTTPServer((host, port), make_handler(self.desk, token=token))
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def approval_url(self) -> str:
        return f"http://{self.host}:{self.port}/api/approvals"

    def start(self) -> None:
        # poll_interval 默认 0.5s：测试里反复起停时会把耗时全耗在 shutdown 的等待上
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.02), daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=2)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()