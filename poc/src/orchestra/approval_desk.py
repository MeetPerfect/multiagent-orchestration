"""本地审批台：一个能被 WebhookApprovalGate 真实调用的最小 HTTP 服务。

它扮演"审批系统"那一侧——IM 机器人、工单系统、浏览器里点批准，最终都等价于
给某张审批单写一个 decision。把这条路走通，是为了让"审批闸门"不再只有
测试替身：从 orchestrator → HTTP → 审批人 → HTTP → orchestrator 整条链能跑。

接口（与 approval_webhook.py 的 poll 契约对应）：

    POST /api/approvals                 提交审批单 -> 202 {"ticket_id", "status": "pending"}
    GET  /api/approvals                 工单列表   -> 200 {"tickets": [...], "total", "limit", "offset"}
                                        支持 ?status=pending|approved|denied &limit= &offset=（新的在前）
    GET  /api/approvals/<id>            查工单     -> 200 {"ticket_id", "status", "reason", "operator"}
    POST /api/approvals/<id>/decision   人工决定   -> 200 ticket
    GET  /api/audit                     审计事件   -> 200 {"events": [...]}（未配 audit_path 时为空）
                                        支持 ?event= &ticket_id= &limit=（最近 N 条）过滤
    GET  /                              浏览器审批台（pending 列表 + 批准/拒绝按钮）

可选 bearer 校验：传了 token 时，所有 /api/ 端点都要求 `Authorization: Bearer <token>`；
审批台页面 GET / 不校验（人直接点开）。

持久化：配了 ``audit_path`` 时，``ApprovalDesk(audit_path=..., restore=True)`` 或显式调用
``restore_from_audit()`` 会把 JSONL 审计回放成工单表（created 建单、decided 落状态，
decide_ignored 与无对应建单的 decided 跳过；审计损坏直接抛 ValueError，不半恢复）。
"""

from __future__ import annotations

import hmac
import html
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, urlparse

VALID_STATUSES = ("pending", "approved", "denied")

# 审批单只是几十到几百字节的 JSON 摘要；64KB 足够。不设上限的话一条
# `Content-Length: 999999999` 就能把进程内存打满。
MAX_BODY_BYTES = 64 * 1024

# 列表接口单页上限：调用方传更大的 limit 会被夹到 500，防止一次拉全表
MAX_LIST_LIMIT = 500

# 浏览器审批台"最近已决"最多显示多少条（新的在前）
RECENT_DECIDED_LIMIT = 10


class _BodyError(Exception):
    """请求体校验失败：携带要回给客户端的状态码与错误信息。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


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


def load_audit(path: str | Path) -> list[dict[str, Any]]:
    """读审计 JSONL：文件不存在返回 []；坏行抛 ValueError（带行号），不静默吞掉审计。"""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    with p.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"审计日志第 {lineno} 行不是合法 JSON: {exc}") from exc
            if not isinstance(rec, dict):
                raise ValueError(f"审计日志第 {lineno} 行不是 JSON 对象")  # noqa: TRY004  数据内容错误，调用方统一按 ValueError 处理
            out.append(rec)
    return out


class ApprovalDesk:
    """内存里的审批单账本。线程安全：HTTP 线程与调用方线程都会读写。

    可选 ``audit_path``：把每次建单 / 决策追加写成 JSONL 审计文件（append-only）。
    审计是 fail-closed 的——先落盘再改内存状态，写失败直接抛 OSError、工单保持原样，
    宁可拒批也不留下"批了但没痕迹"的记录。
    """

    def __init__(self, *, audit_path: str | Path | None = None, restore: bool = False) -> None:
        self._lock = threading.Lock()
        self._tickets: dict[str, Ticket] = {}
        self._decided = threading.Condition(self._lock)
        self.audit_path = Path(audit_path) if audit_path is not None else None
        if restore:
            self.restore_from_audit()

    def _audit(self, event: str, **fields: Any) -> None:
        """追加一行 JSONL 审计（调用方持锁）；没配 audit_path 时 no-op。"""
        if self.audit_path is None:
            return
        record = {"event": event, "ts": time.time(), **fields}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def create(self, request: dict[str, Any]) -> Ticket:
        with self._lock:
            ticket = Ticket(id=uuid.uuid4().hex[:12], request=dict(request or {}))
            self._audit(
                "created",
                ticket_id=ticket.id,
                created_at=ticket.created_at,
                request=ticket.request,
            )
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
                self._audit(
                    "decide_ignored",
                    ticket_id=ticket.id,
                    attempted_status="approved" if approved else "denied",
                    operator=operator,
                    reason=reason,
                    current_status=ticket.status,
                )
                return ticket
            new_status = "approved" if approved else "denied"
            final_operator = operator or "unknown"
            final_reason = reason or ("同意" if approved else "拒绝")
            decided_at = time.time()
            # 先落审计再改内存状态：审计写失败 → 异常上抛，工单保持 pending
            self._audit(
                "decided",
                ticket_id=ticket.id,
                status=new_status,
                operator=final_operator,
                reason=final_reason,
                decided_at=decided_at,
            )
            ticket.status = new_status
            ticket.operator = final_operator
            ticket.reason = final_reason
            ticket.decided_at = decided_at
            self._decided.notify_all()
            return ticket

    def pending(self) -> list[Ticket]:
        with self._lock:
            return [t for t in self._tickets.values() if t.status == "pending"]

    def all(self) -> list[Ticket]:
        with self._lock:
            return list(self._tickets.values())

    def stats(self) -> dict[str, int]:
        """按状态汇总工单数（供看板/巡检用）；三个状态键始终存在，没有工单时为 0。"""
        with self._lock:
            counts = {status: 0 for status in VALID_STATUSES}
            for ticket in self._tickets.values():
                if ticket.status in counts:
                    counts[ticket.status] += 1
            return {"total": len(self._tickets), **counts}

    def metrics_text(self) -> str:
        """Prometheus 文本暴露格式（0.0.4）的工单数快照：每个状态一个 ``approval_tickets{status=...}`` gauge。

        标签值只来自固定的三个合法状态，不含用户输入；行尾统一 ``\n``，可直接被抓取端解析。
        """
        counts = self.stats()
        lines = [
            "# HELP approval_tickets 审批台当前工单数（按状态：pending / approved / denied）",
            "# TYPE approval_tickets gauge",
        ]
        lines.extend(f'approval_tickets{{status="{status}"}} {counts.get(status, 0)}' for status in VALID_STATUSES)
        return "\n".join(lines) + "\n"

    def restore_from_audit(self) -> int:
        """按审计 JSONL 回放重建工单表（进程重启后恢复），返回恢复的工单数。

        只认 ``created``（建单）与 ``decided``（落状态）两类事件；``decide_ignored`` 是审计噪音、
        跳过；没有对应 ``created`` 的 ``decided`` 也跳过（不凭空造单）。审计文件缺失返回 0；
        损坏抛 ValueError——宁可起不来也不带着半截审批状态对外服务。
        """
        if self.audit_path is None:
            return 0
        events = load_audit(self.audit_path)
        restored: dict[str, Ticket] = {}
        for ev in events:
            tid = ev.get("ticket_id")
            if not isinstance(tid, str) or not tid:
                continue
            kind = ev.get("event")
            if kind == "created":
                req = ev.get("request")
                created_at = ev.get("created_at")
                restored[tid] = Ticket(
                    id=tid,
                    request=dict(req) if isinstance(req, dict) else {},
                    created_at=float(created_at)
                    if isinstance(created_at, (int, float))
                    else 0.0,
                )
            elif kind == "decided":
                ticket = restored.get(tid)
                status = ev.get("status")
                if ticket is None or status not in ("approved", "denied"):
                    continue
                ticket.status = status
                ticket.operator = str(ev.get("operator") or "unknown")
                ticket.reason = str(ev.get("reason") or "")
                decided_at = ev.get("decided_at")
                ticket.decided_at = float(decided_at) if isinstance(decided_at, (int, float)) else None
        with self._lock:
            self._tickets = restored
        return len(restored)

    def query(
        self, *, status: str | None = None, limit: int | None = None, offset: int = 0
    ) -> tuple[list[Ticket], int]:
        """按状态过滤 + 分页，返回 (当前页工单, 过滤后的总数)。

        排序为新的在前（created_at 降序，同刻用 id 兜底保证稳定）；total 不受 limit/offset 影响。
        非法 status / 负 limit / 负 offset 抛 ValueError（由 HTTP 层映射成 400）。
        """
        if status is not None and status not in VALID_STATUSES:
            raise ValueError(f"invalid status (allowed: {', '.join(VALID_STATUSES)})")
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        with self._lock:
            items = list(self._tickets.values())
        if status is not None:
            items = [t for t in items if t.status == status]
        items.sort(key=lambda t: (t.created_at, t.id), reverse=True)
        total = len(items)
        items = items[offset:]
        if limit is not None:
            items = items[:limit]
        return items, total

    def audit_events(
        self,
        *,
        event: str | None = None,
        ticket_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """读回审计事件（持锁，避免读到正在追加的半行）；没配 audit_path 返回 []。

        可选过滤：``event``（created / decided / decide_ignored）、``ticket_id``；
        ``limit`` 取筛选后最近的 N 条（N=0 返回 []，负数抛 ValueError）。
        """
        if limit is not None and limit < 0:
            raise ValueError("limit 必须是非负整数")
        with self._lock:
            if self.audit_path is None:
                return []
            events = load_audit(self.audit_path)
        if event is not None:
            events = [e for e in events if e.get("event") == event]
        if ticket_id is not None:
            events = [e for e in events if e.get("ticket_id") == ticket_id]
        if limit is not None:
            events = events[-limit:] if limit else []
        return events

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
 h2 {{ font-size:15px; margin-top:26px; }}
 .decided {{ background:#fff; border:1px solid #e5e7eb; border-radius:10px; padding:10px 14px;
             margin-bottom:8px; color:#374151; font-size:14px; }}
 .badge-ok {{ color:#16a34a; font-weight:600; }} .badge-no {{ color:#dc2626; font-weight:600; }}
</style>
<h1>审批台</h1>
<div class="meta">待审批 {pending} 张 · 共 {total} 张 · 已批准 {approved} 张 · 已拒绝 {denied} 张</div>
{body}
<h2>最近已决</h2>
{decided_body}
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
    decided = sorted(
        (t for t in tickets if t.status != "pending"),
        key=lambda t: (t.decided_at or 0.0, t.id),
        reverse=True,
    )[:RECENT_DECIDED_LIMIT]
    if not decided:
        decided_body = '<div class="decided empty">暂无已决工单。</div>'
    else:
        drows = []
        for t in decided:
            is_ok = t.status == "approved"
            badge = '<span class="badge-ok">批准</span>' if is_ok else '<span class="badge-no">拒绝</span>'
            drows.append(
                '<div class="decided">'
                f'<span class="tid">#{html.escape(t.id)}</span> · {badge}'
                f' · {html.escape(t.operator or "unknown")}'
                f' · {html.escape(t.reason or "")}'
                "</div>"
            )
        decided_body = "\n".join(drows)
    stats = desk.stats()
    page = _PAGE.format(
        pending=len(pend),
        total=len(tickets),
        approved=stats["approved"],
        denied=stats["denied"],
        body=body,
        decided_body=decided_body,
    )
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
            provided = self.headers.get("Authorization", "")
            expected = f"Bearer {token}"
            # 常数时间比较：不因"前缀对上多少位"的耗时差泄漏 token（连带长度也不泄漏）
            return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                length = 0
            else:
                try:
                    length = int(raw_len)
                except ValueError:
                    raise _BodyError(400, "invalid Content-Length") from None
                if length < 0:
                    raise _BodyError(400, "invalid Content-Length")
                if length > MAX_BODY_BYTES:
                    raise _BodyError(413, f"payload too large (max {MAX_BODY_BYTES} bytes)")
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
            # /api/audit?event=&ticket_id=&limit=
            if parts == ["api", "audit"]:
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                qs = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                event = qs.get("event", [""])[-1] or None
                ticket_id = qs.get("ticket_id", [""])[-1] or None
                limit: int | None = None
                if qs.get("limit", [""])[-1] != "":
                    try:
                        limit = int(qs["limit"][-1])
                    except ValueError:
                        self._send(400, {"error": "limit 必须是非负整数"})
                        return
                    if limit < 0:
                        self._send(400, {"error": "limit 必须是非负整数"})
                        return
                try:
                    events = desk.audit_events(event=event, ticket_id=ticket_id, limit=limit)
                except ValueError as exc:
                    self._send(500, {"error": "audit log corrupted", "detail": str(exc)[:200]})
                    return
                self._send(200, {"events": events})
                return

            # /metrics：Prometheus 文本抓取端点（与 /api/* 同一 Bearer 鉴权）
            if parts == ["metrics"]:
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                self._send(
                    200,
                    desk.metrics_text().encode("utf-8"),
                    "text/plain; version=0.0.4; charset=utf-8",
                )
                return

            # /api/stats：各状态工单数
            if parts == ["api", "stats"]:
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                self._send(200, desk.stats())
                return

            # /api/approvals?status=&limit=&offset=
            if parts == ["api", "approvals"]:
                if not self._authorized():
                    self._send(401, {"error": "unauthorized"})
                    return
                qs = parse_qs(urlparse(self.path).query, keep_blank_values=True)
                status = qs.get("status", [""])[-1] or None
                limit, offset = None, 0
                try:
                    if "limit" in qs and qs["limit"][-1] != "":
                        limit = min(int(qs["limit"][-1]), MAX_LIST_LIMIT)
                    if "offset" in qs and qs["offset"][-1] != "":
                        offset = int(qs["offset"][-1])
                except ValueError:
                    self._send(400, {"error": "limit/offset 必须是整数"})
                    return
                try:
                    tickets, total = desk.query(status=status, limit=limit, offset=offset)
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                self._send(
                    200,
                    {
                        "tickets": [t.to_dict() for t in tickets],
                        "total": total,
                        "limit": limit,
                        "offset": offset,
                    },
                )
                return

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
            try:
                self._handle_post()
            except _BodyError as exc:
                # body 没读完就回包，keep-alive 会让下一个请求读错位 → 直接关连接
                self.close_connection = True
                self._send(exc.status, {"error": exc.message})

        def _handle_post(self) -> None:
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