"""MQ worker：在**独立进程**里消费任务，验证 traceparent 跨进程不断链。

用法：
    python -m orchestra.worker --queue /tmp/q.db --topic scan --spans /tmp/spans.jsonl --max 3

行为：
- 从消息头取 traceparent，解析成上游上下文
- 建一个 `agent.{role}.{step}` 子 span，trace_id 沿用上游、parent 指向上游 span
- 头部缺失或非法时新起一条 trace，并在 span 上打 `trace.invalid_parent=true`，
  不因为脏头部把任务丢掉（可观测性不能成为可用性的前提）
- 处理成功 ack，失败 nack(requeue) 并保留原头部
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .mq import SQLiteQueue
from .tracing import (
    InvalidTraceparent,
    Span,
    _span_id,
    _trace_id,
    parse_traceparent,
    traceparent,
)


def handle(msg, *, role: str, step: str, spans_path: Path, queue=None, result_topic: str | None = None) -> dict[str, Any]:
    attrs: dict[str, Any] = {"agent_role": role, "task_id": msg.payload.get("task_id"), "pid": os.getpid()}
    try:
        ctx = parse_traceparent(msg.traceparent(), msg.tracestate())
    except InvalidTraceparent as exc:
        ctx = None
        attrs["trace.invalid_parent"] = True
        attrs["trace.invalid_reason"] = str(exc)[:120]

    trace_id = ctx.trace_id if ctx else _trace_id()
    parent_span_id = ctx.span_id if ctx else None

    start = time.time_ns()
    # —— 这里放真正的工作；测试里用 payload 控制成功/失败 ——
    work_s = float(msg.payload.get("work_s", 0.0))
    if work_s:
        time.sleep(work_s)
    error = msg.payload.get("fail_with")
    span = Span(
        name=f"agent.{role}.{step}",
        trace_id=trace_id,
        span_id=_span_id(),
        parent_span_id=parent_span_id,
        start_ns=start,
        attributes={
            **attrs,
            "messaging.message_id": msg.id,
            "messaging.delivery_attempt": msg.attempts,
            "status": "error" if error else "ok",
        },
    )
    span.finish()

    spans_path.parent.mkdir(parents=True, exist_ok=True)
    with spans_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(span.to_dict(), ensure_ascii=False) + "\n")

    if queue is not None and result_topic:
        # 回传结果时也要把本进程的 span 作为下游的父 span，
        # 否则回调链在聚合端就断成新 trace
        queue.publish(
            result_topic,
            {
                "task_id": msg.payload.get("task_id"),
                "ok": error is None,
                "span_id": span.span_id,
                "trace_id": trace_id,
            },
            {"traceparent": traceparent(trace_id, span.span_id)},
        )

    return {
        "span_id": span.span_id,
        "trace_id": trace_id,
        "parent_span_id": parent_span_id,
        "error": error,
        "attempt": msg.attempts,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="SQLite 队列 worker")
    ap.add_argument("--queue", required=True)
    ap.add_argument("--topic", required=True)
    ap.add_argument("--spans", required=True, help="span 落盘路径（JSONL）")
    ap.add_argument("--role", default="scanner")
    ap.add_argument("--step", default="scan")
    ap.add_argument("--max", type=int, default=1, help="最多处理多少条")
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--result-topic", help="处理完成后把结果投到这个 topic（带 traceparent）")
    ap.add_argument("--redrive-dead", action="store_true", help="开始消费前把死信重放回 ready（attempts 归零）")
    ap.add_argument("--purge-dead", action="store_true", help="开始消费前物理删除死信")
    args = ap.parse_args()

    q = SQLiteQueue(args.queue)
    if args.redrive_dead:
        n = q.redrive(args.topic)
        print(json.dumps({"action": "redrive-dead", "topic": args.topic, "count": n}, ensure_ascii=False))
    if args.purge_dead:
        n = q.purge_dead(args.topic)
        print(json.dumps({"action": "purge-dead", "topic": args.topic, "count": n}, ensure_ascii=False))
    handled = 0
    while handled < args.max:
        msg = q.consume(args.topic)
        if msg is None:
            break
        result = handle(
            msg,
            role=args.role,
            step=args.step,
            spans_path=Path(args.spans),
            queue=q,
            result_topic=args.result_topic,
        )
        if result["error"] and msg.attempts < args.max_attempts:
            # 重投：头部不动，父 span 才能串上
            q.nack(msg.id, requeue=True)
            print(json.dumps({"msg": msg.id, "action": "requeue", **result}, ensure_ascii=False))
            continue
        if result["error"]:
            q.nack(msg.id, requeue=False)
            print(json.dumps({"msg": msg.id, "action": "dead", **result}, ensure_ascii=False))
        else:
            q.ack(msg.id)
            print(json.dumps({"msg": msg.id, "action": "ack", **result}, ensure_ascii=False))
        handled += 1
    q.close()


if __name__ == "__main__":
    sys.exit(main())