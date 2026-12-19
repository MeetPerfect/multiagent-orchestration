"""真实模型适配层：OpenAI 兼容的 /chat/completions，零第三方依赖。

编排层只认 Agent 协议，所以接真实模型只换这里，orchestrator 一行不改。

错误映射是重点：429/5xx/超时归为可重试，400/401/403/404 归为致命错误——
把鉴权失败当网络抖动重试三次，只会让故障时间乘以三。
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar

from .agents import AgentOutput
from .budget import Budget
from .errors import BudgetExceeded, FatalError, OrchestrationError, RetryableError
from .models import Subtask

# (status, body) 或 (status, body, retry_after_header)：三元组用于把
# Retry-After 一起带回来，两元组照旧支持（不强制所有替身都改签名）
Transport = Callable[..., tuple[int, bytes] | tuple[int, bytes, str | None]]


def _urllib_transport(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, bytes, str | None]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Retry-After")
    except urllib.error.HTTPError as exc:  # 4xx/5xx 也要把 body 带回来做诊断
        return exc.code, exc.read(), exc.headers.get("Retry-After") if exc.headers else None
    except TimeoutError as exc:
        raise RetryableError(
            f"上游响应超时（{timeout:.1f}s）", code="UPSTREAM_TIMEOUT"
        ) from exc


# Retry-After 的上限：个别网关会把 HTTP-date 写成很远的未来（或时钟跑偏），
# 不能因此让一次重试睡上一天——超过一小时的等待夹到一小时。
MAX_RETRY_AFTER_S = 3600.0


def parse_retry_after(raw: str | None, *, now: float | None = None) -> float | None:
    """解析 Retry-After：秒数形式直接返回；HTTP-date 形式按当前时间换算成剩余秒数。

    - 过去的时间 → 0.0（立即可重试），未来超过 MAX_RETRY_AFTER_S → 夹到上限
    - 无法解析 / 负数 / NaN / 非有限值 → None（调用方退回指数退避）
    - ``now`` 可注入（测试用），默认 ``time.time()``；带时区的日期按其时区，裸日期按 UTC
    """
    if not raw:
        return None
    text = str(raw).strip()
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        pass
    else:
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    base = time.time() if now is None else now
    return min(max(dt.timestamp() - base, 0.0), MAX_RETRY_AFTER_S)


class OpenAICompatClient:
    """最小可用客户端：一个 POST，一个 usage。

    生产替换点：retry 由编排层统一做，这里只管单次调用语义。
    """

    RETRYABLE_STATUS: ClassVar[frozenset[int]] = frozenset(
        {408, 409, 425, 429, 500, 502, 503, 504}
    )

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        timeout: float = 60.0,
        transport: Transport | None = None,
        extra_headers: dict[str, str] | None = None,
        user_agent: str = "orchestra-poc/1.0",
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport or _urllib_transport
        self._extra_headers = extra_headers or {}
        # 显式 UA：部分中转/网关会拦截默认的 "Python-urllib/x.y" 直接回 502，
        # 表现为“短请求偶发成功、长请求必挂”，实际与鉴权和长度都无关。
        self.user_agent = user_agent

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.2,
        response_format: str | None = "json_object",
        max_tokens: int | None = None,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """timeout 是"这条链还愿意等多久"，与客户端默认值取较小值。

        固定 60s 的话，即使整条链只剩 5s 预算也会照等——预算拦得住 token，
        拦不住时间。注意底层是线程池里的阻塞 socket：超时能及时返回，
        但已发出的请求本身无法取消（见 poc/README 的已知限制）。
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = {"type": response_format}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": self.user_agent,
            **self._extra_headers,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self.base_url}/chat/completions"

        effective = min(self.timeout, timeout) if timeout is not None else self.timeout
        effective = max(0.05, effective)
        resp = await asyncio.to_thread(self._transport, url, headers, body, effective)
        if len(resp) >= 3:
            status, raw, retry_after_raw = resp[0], resp[1], resp[2]
        else:
            status, raw, retry_after_raw = resp[0], resp[1], None
        raw = bytes(raw)

        if status >= 400:
            message = _extract_error(raw)
            retry_after = parse_retry_after(retry_after_raw)
            if status in self.RETRYABLE_STATUS:
                raise RetryableError(
                    f"HTTP {status}: {message}",
                    code=f"HTTP_{status}",
                    retry_after_s=retry_after,
                )
            raise FatalError(f"HTTP {status}: {message}", code=f"HTTP_{status}")

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RetryableError(f"响应不是合法 JSON: {exc}", code="BAD_RESPONSE") from exc

        # 中转的软拦截：既不报错也不计费，只回一段“反蒸馏”声明，
        # 若当成正常结果会污染 findings（表现为“ok 但 0 token、零发现”），必须重试。
        if _is_relay_block(data):
            raise RetryableError("中转返回反蒸馏拦截页，未产生真实结果", code="RELAY_BLOCKED")
        return data


def _is_relay_block(data: dict[str, Any]) -> bool:
    text = ""
    try:
        text = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError):
        pass
    if "反蒸馏" in text or "反蒸餾" in text or "anti-distillation" in text.lower():
        return True
    usage = data.get("usage") or {}
    # 真实调用必有非零 token；全零说明这一跳根本没落到模型上
    return bool(usage) and int(usage.get("total_tokens") or 0) == 0


def _extract_error(raw: bytes) -> str:
    try:
        data = json.loads(raw)
        return str(data.get("error", {}).get("message", data))[:300]
    except Exception:  # noqa: BLE001 错误体解析失败时回退原文，任意解析异常都走兜底
        return raw.decode("utf-8", "replace")[:300]


@dataclass
class LLMAgent:
    """把一个模型 + 一段系统提示词包装成子 agent。

    要求模型输出 JSON：{"summary": str, "findings": [{"key","value","confidence"}]}；
    解析失败就退化成纯文本 summary，不因为格式问题整支失败。
    """

    role: str
    client: OpenAICompatClient
    system_prompt: str
    temperature: float = 0.2
    max_output_tokens: int = 2_000
    prompt_template: str = "{input}"
    # 给了工具箱才允许模型发起 tool call；没给就纯文本，行为与之前完全一致
    toolbox: Any = None
    max_tool_rounds: int = 3
    _last_messages: list[dict[str, Any]] = field(default_factory=list)

    def _tool_specs(self) -> list[dict[str, Any]] | None:
        if self.toolbox is None:
            return None
        specs = []
        for spec in self.toolbox.available():
            specs.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description or f"工具 {spec.name}",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
        return specs or None

    async def _run_tools(
        self, messages: list[dict[str, Any]], tool_calls: list[dict[str, Any]], budget: Budget
    ) -> None:
        """执行模型发起的工具调用，把结果作为**不可信数据**回填。

        被拒绝的调用（白名单/scope/预算）不是异常退出，而是把错误也回填给模型——
        模型需要看到"你不能调这个"，否则它会一直重试同一个越权工具。
        """
        for call in tool_calls:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            try:
                result = await self.toolbox.call(name, args if isinstance(args, dict) else {})
                content = result.as_prompt_block()
            except OrchestrationError as exc:
                content = (
                    f'<tool_error code="{exc.code}">{exc}</tool_error>\n'
                    f"（该调用已被编排层拒绝，不得重试同一越权工具）"
                )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or name,
                    "name": name,
                    "content": content,
                }
            )

    async def run(self, subtask: Subtask, budget: Budget) -> AgentOutput:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": self.prompt_template.format(input=subtask.input)},
        ]
        self._last_messages = messages

        # 事前拦截：预算已耗尽就不发请求；输出上限取配置与剩余预算的较小值。
        # 注意 max_tokens 只限制输出，usage.total_tokens 还含输入，事后记账仍可能超限，
        # 但单次输出失控的上限被封住了。
        remaining = budget.limits.tokens - budget.tokens_used
        if remaining <= 0:
            raise BudgetExceeded(
                f"token 预算已耗尽: {budget.tokens_used} >= {budget.limits.tokens}",
                code="BUDGET_TOKENS",
            )
        max_tokens = min(self.max_output_tokens, remaining)
        # 把剩余墙钟传下去：client 侧取 min(默认 timeout, 剩余)，不让单次调用
        # 吃掉整条链的时间预算
        # 工具调用和 token 必须记在同一本账上：toolbox 建的时候可能拿到了别的
        # Budget 实例，这里统一成当前子任务的预算，否则工具次数不受这条链约束
        if self.toolbox is not None:
            self.toolbox.budget = budget

        tool_specs = self._tool_specs()
        tokens_used = 0
        text = ""
        for _round in range(self.max_tool_rounds + 1):
            data = await self.client.complete(
                messages,
                temperature=self.temperature,
                max_tokens=max_tokens,
                timeout=budget.remaining_seconds(),
                tools=tool_specs,
            )
            text, tokens = self._parse_choice(data)
            budget.consume_tokens(tokens)
            tokens_used += tokens

            tool_calls = _extract_tool_calls(data)
            if not tool_calls or self.toolbox is None:
                break
            if _round >= self.max_tool_rounds:
                # 已经是最后一轮：再执行工具也拿不到下一轮答复，白花预算，直接收手
                break
            messages.append(
                {"role": "assistant", "content": text or "", "tool_calls": tool_calls}
            )
            await self._run_tools(messages, tool_calls, budget)

        self._last_messages = messages
        summary, findings = parse_structured(text)
        return AgentOutput(
            text=summary,
            tokens=tokens_used,
            tool_calls=budget.tool_calls_used,
            findings=findings,
        )

    @staticmethod
    def _parse_choice(data: dict[str, Any]) -> tuple[str, int]:
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise RetryableError(f"响应结构异常: {exc}", code="BAD_RESPONSE") from exc
        usage = data.get("usage") or {}
        tokens = int(usage.get("total_tokens") or usage.get("completion_tokens") or 0)
        return text, tokens


def _extract_tool_calls(data: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        calls = data["choices"][0]["message"].get("tool_calls") or []
    except (KeyError, IndexError, TypeError):
        return []
    return [c for c in calls if isinstance(c, dict)]


def parse_structured(text: str) -> tuple[str, list[dict[str, Any]]]:
    """从模型输出里抽 summary 与 findings，失败则整段当 summary。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.removeprefix("json")
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        return text.strip(), []

    if not isinstance(obj, dict):
        return text.strip(), []

    summary = str(obj.get("summary") or obj.get("text") or "").strip()
    raw_findings = obj.get("findings") or []
    findings: list[dict[str, Any]] = []
    if isinstance(raw_findings, list):
        for f in raw_findings:
            if not isinstance(f, dict) or "key" not in f:
                continue
            key = str(f["key"]).strip()
            value = str(f.get("value", "")).strip()
            if not key or not value:
                # 缺 key 或 value 的结论无法参与裁决，直接丢弃
                continue
            try:
                conf = float(f.get("confidence", 1.0))
            except (TypeError, ValueError):
                conf = 1.0
            if not math.isfinite(conf):
                conf = 1.0
            # 模型自报置信度钳制到 [0, 1]，防止一票定胜负
            conf = min(1.0, max(0.0, conf))
            findings.append({"key": key, "value": value, "confidence": conf})
    return summary or text.strip(), findings