"""把审批请求接到真实入口：HTTP webhook（阻塞式）与工单轮询（poll）两种契约。

IM 机器人、邮件网关、审批系统（飞书/钉钉/自建）共同的最小契约就两条：
送一张审批单出去，拿回一个"批不批"。这里只实现这个契约，不绑定具体厂商。

两种最常见接线方式：

- ``blocking``：POST 审批单，连接挂着直到有人做决定，响应里直接回结论。
- ``poll``：POST 审批单拿 ``ticket_id``，之后 GET 轮询直到 status 从
  ``pending`` 变成 ``approved`` / ``denied``。

**成败判定只有一条：拿到明确的 ``approved: true`` 才算批准。**
HTTP 非 200、超时、返回体看不懂、字段缺失，全部按"没有批准"处理——
这类通道的默认状态必须是拒绝，否则一次审批服务故障就会变成所有高危操作放行。

poll 模式轮询工单时，网关偶发的 429/5xx 不等于拒绝——按 ``poll_max_errors`` 有限次重试
（间隔 ``poll_interval_s``），成功一次即清零计数；次数耗尽或其他 4xx 仍然 fail-closed。
建单 POST 不重试（非幂等，重发可能建出两张单）。
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from typing import Any

from .approval import ApprovalRequest, Decision

VALID_MODES = ("blocking", "poll")

# 轮询工单时可重试的网关错误：限流与临时性服务端错误；401/403/404 等直接 fail-closed
POLL_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def _parse_decision(data: Any, *, source: str) -> Decision:
    """从对方返回的 JSON 里取审批结论。字段不全/类型不对一律拒绝。"""
    if not isinstance(data, dict):
        return Decision(False, f"审批响应不是 JSON 对象（来自 {source}）", "fail-closed")

    approved = data.get("approved")
    if approved is True:
        ok = True
    elif approved is False:
        ok = False
    else:
        # 没给 approved，或给了 "yes"/1 这类含糊值：不猜，按未批准处理
        return Decision(
            False,
            f"审批响应缺少明确的 approved 布尔值（来自 {source}）",
            "fail-closed",
        )

    return Decision(
        approved=ok,
        reason=str(data.get("reason") or ("同意" if ok else "未说明原因")),
        operator=str(data.get("operator") or "webhook"),
    )


class WebhookApprovalGate:
    """审批请求走 HTTP 送到外部审批系统。

    ``transport`` 可注入：签名 ``(method, url, headers, body, timeout) -> (status, body_bytes)``，
    不注入时用 urllib。测试里注入替身可以覆盖慢响应/坏响应，真实联调用默认实现。
    """

    def __init__(
        self,
        url: str,
        *,
        mode: str = "blocking",
        token: str | None = None,
        timeout_s: float = 10.0,
        poll_interval_s: float = 0.5,
        poll_max_errors: int = 3,
        transport: Any = None,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"mode 只能是 {VALID_MODES}，收到 {mode!r}")
        if poll_max_errors < 0:
            raise ValueError("poll_max_errors 不能为负数")
        self.url = url.rstrip("/")
        self.mode = mode
        self.token = token
        self.timeout_s = timeout_s
        self.poll_interval_s = poll_interval_s
        self.poll_max_errors = poll_max_errors
        self._transport = transport or self._urllib_request

    # -- 传输层 ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "orchestra-poc/1.0",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _urllib_request(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            exc.close()
            return exc.code, raw

    def _call(
        self, method: str, url: str, payload: dict[str, Any] | None = None
    ) -> tuple[int, Any]:
        body = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        )
        status, raw = self._transport(method, url, self._headers(), body, self.timeout_s)
        try:
            data = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            data = None
        return status, data

    # -- 两种模式 -------------------------------------------------------
    async def request(self, req: ApprovalRequest) -> Decision:
        if self.mode == "blocking":
            return await self._request_blocking(req)
        return await self._request_poll(req)

    async def _request_blocking(self, req: ApprovalRequest) -> Decision:
        status, data = await asyncio.to_thread(self._call, "POST", self.url, req.to_dict())
        if status < 200 or status >= 300:
            return Decision(
                False, f"审批网关返回 HTTP {status}", "fail-closed"
            )
        return _parse_decision(data, source=f"blocking {self.url}")

    async def _request_poll(self, req: ApprovalRequest) -> Decision:
        status, data = await asyncio.to_thread(self._call, "POST", self.url, req.to_dict())
        if status < 200 or status >= 300 or not isinstance(data, dict):
            return Decision(False, f"审批网关未能受理: HTTP {status}", "fail-closed")

        ticket_id = data.get("ticket_id") or data.get("id")
        if not ticket_id:
            # 有的实现直接同步回结论（POST 即决），也接受
            if "approved" in data:
                return _parse_decision(data, source=f"poll {self.url}")
            return Decision(False, "审批网关未返回 ticket_id", "fail-closed")

        ticket_url = f"{self.url}/{ticket_id}"
        consecutive_errors = 0
        while True:
            status, data = await asyncio.to_thread(self._call, "GET", ticket_url)
            if status < 200 or status >= 300:
                # 网关偶发限流/抖动：有限次重试，不把"这次没查成"当成"拒绝"
                if status in POLL_RETRYABLE_STATUS and consecutive_errors < self.poll_max_errors:
                    consecutive_errors += 1
                    await asyncio.sleep(self.poll_interval_s)
                    continue
                return Decision(False, f"查询工单失败: HTTP {status}", "fail-closed")
            consecutive_errors = 0
            if not isinstance(data, dict):
                return Decision(False, "工单查询响应不是 JSON 对象", "fail-closed")

            state = str(data.get("status") or "").lower()
            if state in ("approved", "denied", "rejected"):
                decision = _parse_decision(
                    {"approved": state == "approved", **data}, source=f"poll {self.url}"
                )
                return decision
            if state and state not in ("pending", "waiting", "open"):
                return Decision(False, f"未知工单状态: {state!r}", "fail-closed")
            # pending：等一会儿再查；总等待时长由 request_approval(timeout_s=...) 的
            # wait_for 兜底，这里不需要自己设总超时（被取消即返回拒绝）
            await asyncio.sleep(self.poll_interval_s)