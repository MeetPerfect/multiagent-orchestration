"""单 agent 基线：同一批子任务用"一个大上下文串行做完"。

存在的唯一目的是给多智能体一个对照物——没有基线，"并行省了多少"
和"质量掉了多少"都无从判断。
"""

from __future__ import annotations

import asyncio
import time

from .agents import Agent
from .budget import Budget, BudgetLimits
from .errors import OrchestrationError
from .models import Status, Subtask, SubtaskResult, TaskRun


class SingleAgentRunner:
    """把所有子任务拼进一个上下文，串行执行。

    context_overhead_tokens 模拟上下文变长带来的额外输入成本——
    这是多 agent 相对单 agent 最真实的成本优势来源。
    """

    def __init__(
        self,
        agent: Agent,
        limits: BudgetLimits | None = None,
        *,
        context_overhead_tokens: int = 0,
    ) -> None:
        self.agent = agent
        self.limits = limits or BudgetLimits(tokens=1_000_000, seconds=600)
        self.context_overhead_tokens = context_overhead_tokens

    async def run(self, task_id: str, subtasks: list[Subtask]) -> TaskRun:
        started = time.monotonic()
        results: list[SubtaskResult] = []
        carried = 0  # 已累积的上下文长度

        for st in subtasks:
            budget = Budget(self.limits)
            budget.consume_tokens(carried)
            try:
                out = await asyncio.wait_for(
                    self.agent.run(st, budget), timeout=budget.remaining_seconds()
                )
                r = SubtaskResult(
                    subtask_id=st.id,
                    status=Status.OK,
                    summary=out.text,
                    tokens=budget.tokens_used,
                    tool_calls=budget.tool_calls_used,
                    attempts=1,
                )
                carried = int(budget.tokens_used * 0.6) + self.context_overhead_tokens
            except TimeoutError:
                r = SubtaskResult(
                    subtask_id=st.id,
                    status=Status.TIMEOUT,
                    error_code="BUDGET_WALL_TIME",
                    error_message="串行执行超时",
                    tokens=budget.tokens_used,
                )
            except OrchestrationError as exc:
                r = SubtaskResult(
                    subtask_id=st.id,
                    status=Status.FAILED,
                    error_code=exc.code,
                    error_message=str(exc),
                    tokens=budget.tokens_used,
                )
            except Exception as exc:  # noqa: BLE001 单 agent 也必须有兜底，任意异常都转失败结果
                r = SubtaskResult(
                    subtask_id=st.id,
                    status=Status.FAILED,
                    error_code="UNEXPECTED",
                    error_message=repr(exc),
                    tokens=budget.tokens_used,
                )
            results.append(r)

        run = TaskRun(
            task_id=task_id,
            results=results,
            wall_ms=int((time.monotonic() - started) * 1000),
        )
        run.total_tokens = sum(r.tokens for r in results)
        run.total_tool_calls = sum(r.tool_calls for r in results)

        failed_required = [
            r for r, st in zip(results, subtasks) if st.required and r.status != Status.OK
        ]
        degraded = [
            r for r, st in zip(results, subtasks) if not st.required and r.status != Status.OK
        ]
        run.status = (
            Status.FAILED if failed_required else (Status.DEGRADED if degraded else Status.OK)
        )
        run.degraded = run.status is Status.DEGRADED
        return run