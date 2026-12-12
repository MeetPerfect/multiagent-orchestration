"""三级预算：output token、墙钟、工具调用次数，任一触顶即终止。

预算按单子任务一份，不是全局一份——多 agent 成本失控几乎都是
因为"只有全局预算，没有单任务预算"。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .errors import BudgetExceeded


@dataclass
class BudgetLimits:
    """经验值，按压测结果调整。"""

    tokens: int = 8_000
    seconds: float = 120.0
    tool_calls: int = 12


class Budget:
    """单个子任务的消耗账本。

    每次 LLM 调用后 consume_tokens，每次工具调用前 tool_call()，
    任一超限立刻抛 BudgetExceeded，由编排层转成 TIMEOUT/FAILED。
    """

    def __init__(self, limits: BudgetLimits | None = None, *, clock=time.monotonic) -> None:
        self.limits = limits or BudgetLimits()
        self._clock = clock
        self._start = clock()
        self.tokens_used = 0
        self.tool_calls_used = 0

    # --- 消耗 ---------------------------------------------------------
    def consume_tokens(self, n: int) -> None:
        if n < 0:
            raise ValueError("token 消耗不能为负")
        self.tokens_used += n
        if self.tokens_used > self.limits.tokens:
            raise BudgetExceeded(
                f"token 预算超限: {self.tokens_used} > {self.limits.tokens}",
                code="BUDGET_TOKENS",
            )

    def tool_call(self) -> None:
        self.tool_calls_used += 1
        if self.tool_calls_used > self.limits.tool_calls:
            raise BudgetExceeded(
                f"工具调用预算超限: {self.tool_calls_used} > {self.limits.tool_calls}",
                code="BUDGET_TOOL_CALLS",
            )

    # --- 观测 ---------------------------------------------------------
    @property
    def elapsed(self) -> float:
        return self._clock() - self._start

    def remaining_seconds(self) -> float:
        return max(0.0, self.limits.seconds - self.elapsed)

    def check_time(self) -> None:
        if self.elapsed > self.limits.seconds:
            raise BudgetExceeded(
                f"墙钟预算超限: {self.elapsed:.2f}s > {self.limits.seconds}s",
                code="BUDGET_WALL_TIME",
            )

    def snapshot(self) -> dict[str, float | int]:
        return {
            "tokens_used": self.tokens_used,
            "tokens_limit": self.limits.tokens,
            "tool_calls_used": self.tool_calls_used,
            "tool_calls_limit": self.limits.tool_calls,
            "elapsed_s": round(self.elapsed, 3),
            "wall_limit_s": self.limits.seconds,
        }