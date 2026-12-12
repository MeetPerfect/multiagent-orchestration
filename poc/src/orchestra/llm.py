"""真实模型适配层：OpenAI 兼容的 /chat/completions，零第三方依赖。

编排层只认 Agent 协议，所以接真实模型只换这里，orchestrator 一行不改。

错误映射是重点：429/5xx/超时归为可重试，400/401/403/404 归为致命错误——
把鉴权失败当网络抖动重试三次，只会让故障时间乘以三。
"""

from __future__ import annotations

import asyncio
import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from .agents import AgentOutput
from .budget import Budget
from .errors import BudgetExceeded, FatalError, RetryableError
from .models import Subtask

Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


def _urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:  # 4xx/5xx 也要把 body 带回来做诊断
        return exc.code, exc.read()


class OpenAICompatClient:
    """最小可用客户端：一个 POST，一个 usage。

    生产替换点：retry 由编排层统一做，这里只管单次调用语义。
    """

    RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        timeout: float = 60.0,
        transport: Transport | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._transport = transport or _urllib_transport
        self._extra_headers = extra_headers or {}

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.2,
        response_format: str | None = "json_object",
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format:
            payload["response_format"] = {"type": response_format}

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            **self._extra_headers,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self.base_url}/chat/completions"

        status, raw = await asyncio.to_thread(
            self._transport, url, headers, body, self.timeout
        )

        if status >= 400:
            message = _extract_error(raw)
            if status in self.RETRYABLE_STATUS:
                raise RetryableError(f"HTTP {status}: {message}", code=f"HTTP_{status}")
            raise FatalError(f"HTTP {status}: {message}", code=f"HTTP_{status}")

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RetryableError(f"响应不是合法 JSON: {exc}", code="BAD_RESPONSE") from exc


def _extract_error(raw: bytes) -> str:
    try:
        data = json.loads(raw)
        return str(data.get("error", {}).get("message", data))[:300]
    except Exception:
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
    _last_messages: list[dict[str, str]] = field(default_factory=list)

    async def run(self, subtask: Subtask, budget: Budget) -> AgentOutput:
        messages = [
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
        data = await self.client.complete(
            messages, temperature=self.temperature, max_tokens=max_tokens
        )
        text, tokens = self._parse_choice(data)
        budget.consume_tokens(tokens)

        summary, findings = parse_structured(text)
        return AgentOutput(text=summary, tokens=tokens, tool_calls=0, findings=findings)

    @staticmethod
    def _parse_choice(data: dict[str, Any]) -> tuple[str, int]:
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise RetryableError(f"响应结构异常: {exc}", code="BAD_RESPONSE") from exc
        usage = data.get("usage") or {}
        tokens = int(usage.get("total_tokens") or usage.get("completion_tokens") or 0)
        return text, tokens


def parse_structured(text: str) -> tuple[str, list[dict[str, Any]]]:
    """从模型输出里抽 summary 与 findings，失败则整段当 summary。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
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