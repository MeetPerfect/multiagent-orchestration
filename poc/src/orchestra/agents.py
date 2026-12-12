"""子 agent 接口与可配置的假实现。

假实现让编排逻辑与模型解耦：先把预算、重试、幂等、降级跑通，
再换成真实 LLM 调用，编排层一行不改。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

from .budget import Budget
from .errors import FatalError, RetryableError
from .models import Subtask


@dataclass
class AgentOutput:
    text: str
    tokens: int = 0
    tool_calls: int = 0
    # 结构化结论，供归并阶段裁决：[{key, value, confidence}]
    findings: list[dict] = field(default_factory=list)


class Agent(Protocol):
    role: str

    async def run(self, subtask: Subtask, budget: Budget) -> AgentOutput: ...


@dataclass
class FakeAgent:
    """可注入行为的假 agent，用于测试与基准。

    fail_times: 前 N 次抛 RetryableError（模拟瞬时故障）
    fatal: 直接抛 FatalError
    hang_s: 模拟长时间无响应，配合墙钟预算
    """

    role: str = "worker"
    latency_s: float = 0.02
    tokens: int = 320
    tool_calls: int = 1
    fail_times: int = 0
    crash_times: int = 0
    fatal: bool = False
    hang_s: float = 0.0
    claims: dict[str, str] = field(default_factory=dict)
    confidence: float = 1.0
    _seen: dict[str, int] = field(default_factory=dict)
    _crashes_left: int | None = None

    async def run(self, subtask: Subtask, budget: Budget) -> AgentOutput:
        if self.fatal:
            raise FatalError("输入校验失败", code="INVALID_INPUT")

        # 崩溃按"整个 agent 实例"计一次：模拟进程崩在某个分支上，
        # 而不是每个分支都崩一次（后者会让续跑用例永远没有已完成分支）
        if self._crashes_left is None:
            self._crashes_left = self.crash_times
        if self._crashes_left > 0:
            self._crashes_left -= 1
            raise RuntimeError("模拟进程崩溃")

        seen = self._seen.get(subtask.id, 0)
        if seen < self.fail_times:
            self._seen[subtask.id] = seen + 1
            raise RetryableError("上游 503", code="UPSTREAM_503")

        for _ in range(self.tool_calls):
            budget.tool_call()

        if self.hang_s:
            await asyncio.sleep(self.hang_s)
        else:
            await asyncio.sleep(self.latency_s)

        budget.consume_tokens(self.tokens)
        return AgentOutput(
            text=f"[{self.role}] {subtask.kind.value}: {subtask.input[:40]}",
            tokens=self.tokens,
            tool_calls=self.tool_calls,
            findings=[
                {"key": k, "value": v, "confidence": self.confidence}
                for k, v in self.claims.items()
            ],
        )