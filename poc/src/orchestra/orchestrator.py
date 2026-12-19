"""扇出-汇聚编排器。

关键设计：
1. 每个子任务独立 Task：一个分支失败/超时不影响其他分支收集结果。
2. 子任务内部异常全部收敛成 SubtaskResult，不向 TaskGroup 抛异常——避免
   一个分支炸掉把兄弟分支全 cancel 掉。
3. 归并阶段再按 required 判定整体成败：必选失败 → 整体失败；可选失败 → 降级。
4. 幂等键在真正调用 agent 前查、成功后写，重复执行不会产生重复副作用。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from .agents import Agent
from .approval import ApprovalDenied, ApprovalGate, build_request, request_approval
from .budget import Budget, BudgetLimits
from .checkpoint import CheckpointStore, RunState
from .errors import BudgetExceeded, OrchestrationError
from .idempotency import ResultStore
from .models import Status, Subtask, SubtaskResult, TaskRun
from .quota import QuotaManager
from .retry import RetryPolicy, call_with_retry


@dataclass
class OrchestratorConfig:
    limits: BudgetLimits = None  # type: ignore[assignment]
    retry: RetryPolicy = None  # type: ignore[assignment]
    max_concurrency: int = 8
    approval_timeout_s: float = 300.0
    # 写进 span 的模型标识。没有它，"换模型后失败率怎么变"只能靠外部记录，
    # trace 里查不到出处
    model_id: str = ""

    def __post_init__(self) -> None:
        if self.limits is None:
            self.limits = BudgetLimits()
        if self.retry is None:
            self.retry = RetryPolicy()


class Orchestrator:
    def __init__(
        self,
        agents: dict[str, Agent],
        store: ResultStore,
        config: OrchestratorConfig | None = None,
        *,
        on_span: Callable[[dict], None] | None = None,
        gate: ApprovalGate | None = None,
        checkpoints: CheckpointStore | None = None,
        quota: QuotaManager | None = None,
        ledger=None,  # TokenLedger | None，避免循环导入不写死类型
    ) -> None:
        self.agents = agents
        self.store = store
        self.config = config or OrchestratorConfig()
        self._sem = asyncio.Semaphore(self.config.max_concurrency)
        self._on_span = on_span
        self.gate = gate
        self.checkpoints = checkpoints
        self.quota = quota
        self.ledger = ledger
        self._state_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    async def run(
        self, task_id: str, subtasks: list[Subtask], *, tenant: str = "default"
    ) -> TaskRun:
        # 入口检查 + 预占合成一个原子动作：额度已耗尽就别再发请求；同时占住
        # 本次 run 的预估额度，避免两个并发 run 都在入口读到"还有额度"
        reservation = (
            self.ledger.reserve(tenant, self.ledger.config.reserve_per_run)
            if self.ledger is not None
            else None
        )
        try:
            if self.quota is not None:
                self.quota.check_subtask_count(len(subtasks))
                async with self.quota.slot(tenant):
                    run = await self._run_inner(task_id, subtasks)
            else:
                run = await self._run_inner(task_id, subtasks)
        except BaseException:
            # 任何异常路径（含取消）都必须退还预占，否则额度会永久泄漏
            if reservation is not None:
                reservation.release()
            raise

        if reservation is not None:
            # 按实际消耗结算并退还差额；超额也记真实账，由下一次 run 的入口检查拒绝
            reservation.settle(run.total_tokens)
        return run

    async def _run_inner(self, task_id: str, subtasks: list[Subtask]) -> TaskRun:
        started = time.monotonic()
        state = self.checkpoints.get(task_id) if self.checkpoints else None
        if state is None:
            state = RunState(task_id=task_id)

        results = await asyncio.gather(
            *(self._run_one(task_id, st, state) for st in subtasks),
        )
        wall_ms = int((time.monotonic() - started) * 1000)
        self._emit_merge(task_id, results, wall_ms)

        run = TaskRun(task_id=task_id, results=list(results), wall_ms=wall_ms)
        # 缓存命中不产生实际消耗，汇总成本时排除，避免重复计费
        billed = [r for r in run.results if not (r.from_cache or r.resumed)]
        run.total_tokens = sum(r.tokens for r in billed)
        run.total_tool_calls = sum(r.tool_calls for r in billed)

        required_failed = [
            r
            for r, st in zip(run.results, subtasks)
            if st.required and r.status not in (Status.OK, Status.DEGRADED)
        ]
        optional_failed = [
            r
            for r, st in zip(run.results, subtasks)
            if not st.required and r.status not in (Status.OK, Status.DEGRADED)
        ]

        if required_failed:
            run.status = Status.FAILED
        elif optional_failed:
            run.status = Status.DEGRADED
            run.degraded = True
        else:
            run.status = Status.OK

        state.status = run.status.value
        state.updated_at = time.time()
        if self.checkpoints:
            self.checkpoints.put(state)
        return run

    # ------------------------------------------------------------------
    async def _run_one(
        self, task_id: str, subtask: Subtask, state: RunState | None = None
    ) -> SubtaskResult:
        async with self._sem:
            key = subtask.idempotency_key(task_id)

            # 断点续跑：已完成的分支直接复用，不再调用 agent
            if state is not None and subtask.id in state.completed:
                resumed = SubtaskResult.from_dict(state.completed[subtask.id])
                resumed.resumed = True
                self._emit("resumed", task_id, subtask, resumed)
                return resumed

            cached = self.store.get(key)
            if cached is not None:
                cached.status = Status.OK
                # 缓存里存的是首次执行的 subtask_id，命中时修正为当前子任务
                cached.subtask_id = subtask.id
                self._emit("cache_hit", task_id, subtask, cached)
                return cached

            budget = Budget(self.config.limits)
            started = time.monotonic()

            try:
                if subtask.requires_approval:
                    decision = await request_approval(
                        self.gate,
                        build_request(task_id, subtask),
                        timeout_s=self.config.approval_timeout_s,
                    )
                    if not decision.approved:
                        raise ApprovalDenied(
                            f"审批未通过: {decision.reason}", code="APPROVAL_DENIED"
                        )
                result, attempts = await call_with_retry(
                    lambda: self._invoke(subtask, budget),
                    self.config.retry,
                    on_attempt=lambda n, exc: self._emit_attempt(task_id, subtask, n, exc),
                    # 等到头也没预算了就别等：把墙钟留给别的分支比自己空转有价值
                    remaining_s=budget.remaining_seconds,
                )
            except TimeoutError:
                return self._fail(
                    task_id,
                    subtask,
                    Status.TIMEOUT,
                    BudgetExceeded("子任务执行超时", code="BUDGET_WALL_TIME"),
                    started,
                    budget,
                )
            except BudgetExceeded as exc:
                return self._fail(task_id, subtask, Status.TIMEOUT, exc, started, budget)
            except OrchestrationError as exc:
                return self._fail(task_id, subtask, Status.FAILED, exc, started, budget)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 分支任意异常都转失败结果，不让一条链炸全崩
                return self._fail(
                    task_id,
                    subtask,
                    Status.FAILED,
                    OrchestrationError(f"未预期异常: {exc!r}", code="UNEXPECTED"),
                    started,
                    budget,
                )

            result.elapsed_ms = int((time.monotonic() - started) * 1000)
            result.attempts = attempts
            self.store.put(key, result)

            if state is not None and self.checkpoints is not None:
                async with self._state_lock:
                    state.mark_done(result)
                    self.checkpoints.put(state)
            self._emit("subtask_ok", task_id, subtask, result)
            return result

    async def _invoke(self, subtask: Subtask, budget: Budget) -> SubtaskResult:
        agent = self.agents.get(subtask.role)
        if agent is None:
            raise OrchestrationError(
                f"未注册的 role: {subtask.role}", code="UNKNOWN_ROLE"
            )

        budget.check_time()
        remaining = budget.remaining_seconds()
        if remaining <= 0:
            raise BudgetExceeded("墙钟预算已耗尽", code="BUDGET_WALL_TIME")

        out = await asyncio.wait_for(agent.run(subtask, budget), timeout=remaining)
        return SubtaskResult(
            subtask_id=subtask.id,
            status=Status.OK,
            summary=out.text,
            tokens=budget.tokens_used,
            tool_calls=budget.tool_calls_used,
            findings=list(out.findings),
        )

    # ------------------------------------------------------------------
    def _fail(
        self,
        task_id: str,
        subtask: Subtask,
        status: Status,
        exc: OrchestrationError,
        started: float,
        budget: Budget,
    ) -> SubtaskResult:
        result = SubtaskResult(
            subtask_id=subtask.id,
            status=status,
            error_code=exc.code,
            error_message=str(exc),
            tokens=budget.tokens_used,
            tool_calls=budget.tool_calls_used,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        self._emit("subtask_fail", task_id, subtask, result)
        return result

    def _emit_attempt(self, task_id: str, subtask: Subtask, attempt: int, exc: Exception) -> None:
        """重试在 span 树里必须可见，否则"重试救回了多少"永远算不出来。"""
        if self._on_span is None:
            return
        code = getattr(exc, "code", None)
        retryable = bool(getattr(exc, "retryable", False))
        self._on_span(
            {
                "event": "attempt_fail",
                "span": f"agent.{subtask.role}.attempt",
                "task_id": task_id,
                "subtask_id": subtask.id,
                "attempt": attempt,
                "error_code": code,
                "retryable": retryable,
                "retry_after_s": getattr(exc, "retry_after_s", None),
                "model": self.config.model_id,
            }
        )

    def _emit_merge(self, task_id: str, results: list[SubtaskResult], wall_ms: int) -> None:
        """归并阶段不能是黑盒：要知道几片成功、几片降级、多少条来自缓存/续跑。"""
        if self._on_span is None:
            return
        ok = sum(1 for r in results if r.status in (Status.OK, Status.DEGRADED))
        self._on_span(
            {
                "event": "merge",
                "span": "orchestrator.merge",
                "task_id": task_id,
                "subtasks": len(results),
                "ok": ok,
                "failed": len(results) - ok,
                "from_cache": sum(1 for r in results if r.from_cache),
                "resumed": sum(1 for r in results if r.resumed),
                "tokens": sum(r.tokens for r in results if not (r.from_cache or r.resumed)),
                "wall_ms": wall_ms,
                "model": self.config.model_id,
                "elapsed_ms": wall_ms,
            }
        )

    def _emit(self, event: str, task_id: str, subtask: Subtask, result: SubtaskResult) -> None:
        if self._on_span is None:
            return
        self._on_span(
            {
                "event": event,
                "span": f"agent.{subtask.role}.{subtask.kind.value}",
                "task_id": task_id,
                "subtask_id": subtask.id,
                "status": result.status.value,
                "tokens": result.tokens,
                "tool_calls": result.tool_calls,
                "elapsed_ms": result.elapsed_ms,
                "error_code": result.error_code,
                "attempts": result.attempts,
                "from_cache": result.from_cache,
                "model": self.config.model_id,
            }
        )