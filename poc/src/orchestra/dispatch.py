"""MQ 扇出调度器：把子任务投到队列、由别的进程消费、汇总结果。

它替代的是 `Orchestrator` 里的 `asyncio.gather` —— 同一套子任务语义，
但执行单元换成独立进程，因此必须解决两件本地协程不需要解决的事：

1. **链路透传**：每条消息头带 traceparent，worker 建的 span 才能挂在本次 run 下
2. **结果聚合**：worker 处理完把结果投回 results topic，同样带头；
   丢了头，聚合端的回调链就会各自成一条新 trace，排障时对不上号

不在这里做重试：重试属于队列语义（at-least-once + 可见性超时），
调度器只负责"投出去 - 收回来 - 超时就标记缺失"，避免两套重试互相打架。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

from .models import Status, Subtask, SubtaskResult
from .mq import SQLiteQueue
from .tracing import SpanCollector, traceparent


@dataclass
class DispatchConfig:
    task_topic: str = "scan"
    result_topic: str = "results"
    timeout_s: float = 120.0
    poll_s: float = 0.02


@dataclass
class DispatchReport:
    results: list[SubtaskResult]
    missing: list[str] = field(default_factory=list)
    trace_id: str = ""

    @property
    def status(self) -> Status:
        if self.missing:
            return Status.DEGRADED
        return Status.OK if all(r.status == Status.OK for r in self.results) else Status.DEGRADED


class MQDispatcher:
    def __init__(
        self,
        queue: SQLiteQueue,
        *,
        config: DispatchConfig | None = None,
        collector: SpanCollector | None = None,
        submitter_span_id: str | None = None,
    ) -> None:
        self.queue = queue
        self.config = config or DispatchConfig()
        self.collector = collector or SpanCollector()
        # 上游 span：默认用采集器的 root，调用方也可显式给（例如上游是 HTTP 请求）
        self.submitter_span_id = submitter_span_id or self.collector.root_span_id

    @property
    def trace_id(self) -> str:
        return self.collector.trace_id

    def header(self) -> dict[str, str]:
        return {"traceparent": traceparent(self.trace_id, self.submitter_span_id)}

    def publish(self, subtasks: Iterable[Subtask]) -> list[str]:
        ids = []
        for st in subtasks:
            self.queue.publish(
                self.config.task_topic,
                {"task_id": st.id, "kind": st.kind.value, "role": st.role, "input": st.input},
                self.header(),
            )
            ids.append(st.id)
        return ids

    async def run(self, task_id: str, subtasks: list[Subtask]) -> DispatchReport:
        if not subtasks:
            return DispatchReport(results=[], trace_id=self.trace_id)

        expected = {st.id: st for st in subtasks}
        self.publish(subtasks)

        collected: dict[str, SubtaskResult] = {}
        started = time.monotonic()
        while len(collected) < len(expected) and time.monotonic() - started < self.config.timeout_s:
            msg = await asyncio.to_thread(self.queue.consume, self.config.result_topic)
            if msg is None:
                await asyncio.sleep(self.config.poll_s)
                continue
            await asyncio.to_thread(self.queue.ack, msg.id)
            sid = str(msg.payload.get("task_id") or "")
            if sid not in expected or sid in collected:
                continue
            ok = bool(msg.payload.get("ok"))
            collected[sid] = SubtaskResult(
                subtask_id=sid,
                status=Status.OK if ok else Status.FAILED,
                summary=str(msg.payload.get("summary") or ""),
                error_code=None if ok else str(msg.payload.get("error_code") or "WORKER_ERROR"),
                tokens=int(msg.payload.get("tokens") or 0),
            )

        missing = [sid for sid in expected if sid not in collected]
        return DispatchReport(
            results=[collected[sid] for sid in expected if sid in collected],
            missing=missing,
            trace_id=self.trace_id,
        )