"""MQ worker：在**独立进程**里消费任务，验证 traceparent 跨进程不断链。

用法：
    python -m orchestra.worker --queue /tmp/q.db --topic scan --spans /tmp/spans.jsonl --max 3

行为：
- 从消息头取 traceparent，解析成上游上下文
- 建一个 `agent.{role}.{step}` 子 span，trace_id 沿用上游、parent 指向上游 span
- 头部缺失或非法时新起一条 trace，并在 span 上打 `trace.invalid_parent=true`，
  不因为脏头部把任务丢掉（可观测性不能成为可用性的前提）
- 处理成功 ack，失败 nack(requeue) 并保留原头部
- 处理期间后台续租：按可见期的 1/3 周期调 ``extend_visibility``，长任务超过可见性超时也不会被重投
  （``--visibility-s`` 默认 30s；续租返回 False 说明消息已被重投给别的 worker，立刻停手不抢）
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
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


def install_stop_handler(stop_event: threading.Event) -> bool:
    """把 SIGTERM 转成「处理完当前这条就停」的软停止信号，返回是否安装成功。

    不在 handler 里直接退出：当前消息可能正处在 ack/nack 与结果回传之间，
    半途退出会留下"做完了没确认"的重复投递。只置事件，主循环在下一次取消息前看到。
    """
    if not hasattr(signal, "SIGTERM"):
        return False

    def _on_term(signum: int, frame: Any) -> None:
        stop_event.set()

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        # 非主线程或平台不支持注册 handler：退化为不处理 SIGTERM
        return False
    return True


class VisibilityHeartbeat:
    """处理期间后台续租：每 ``visibility_s / 3`` 调一次 ``extend_visibility``，直到 stop()。

    - 续租成功计数 ``extended``；
    - 续租返回 False（消息已 ack / 已过期被重投给别人，attempts 对不上）→ 置 ``lost=True`` 并退出线程；
    - 线程为 daemon，``stop()`` 通过 Event 立刻唤醒，不额外 sleep。
    """

    def __init__(
        self,
        queue: SQLiteQueue,
        msg_id: int,
        visibility_s: float,
        attempts: int,
        *,
        interval_s: float | None = None,
    ) -> None:
        if visibility_s <= 0:
            raise ValueError("visibility_s 必须大于 0")
        self.queue = queue
        self.msg_id = msg_id
        self.visibility_s = visibility_s
        self.attempts = attempts
        self.interval_s = interval_s if interval_s is not None else visibility_s / 3
        if self.interval_s <= 0:
            raise ValueError("interval_s 必须大于 0")
        self.extended = 0
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            ok = self.queue.extend_visibility(
                self.msg_id, self.visibility_s, expected_attempts=self.attempts
            )
            if ok:
                self.extended += 1
            else:
                self.lost = True
                return


MAX_RETRY_BACKOFF_S = 300.0


def retry_delay(attempt: int, base_s: float, *, max_s: float = MAX_RETRY_BACKOFF_S) -> float:
    """失败重投前的退避秒数：``base_s * 2 ** (attempt - 1)``，封顶 ``max_s``。

    ``attempt`` 是刚失败那次投递的 attempts（>=1）；``base_s == 0`` 表示不等待；
    ``attempt < 1``、``base_s < 0``、``max_s <= 0`` 抛 ``ValueError``。
    """
    if attempt < 1:
        raise ValueError("attempt 必须 >= 1")
    if base_s < 0:
        raise ValueError("base_s 不能为负数")
    if max_s <= 0:
        raise ValueError("max_s 必须大于 0")
    if base_s == 0:
        return 0.0
    return float(min(max_s, base_s * (2 ** (attempt - 1))))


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
    ap.add_argument(
        "--redrive-delay-s", type=float, default=0.0, help="配合 --redrive-dead：重放后延迟多少秒才可见（默认 0 立即）"
    )
    ap.add_argument("--purge-dead", action="store_true", help="开始消费前物理删除死信")
    ap.add_argument(
        "--purge-dead-ids",
        default="",
        help="只删除指定 id 的死信（逗号分隔正整数）；与 --purge-dead / --redrive-dead / --list-dead / --stats 互斥",
    )
    ap.add_argument("--list-dead", action="store_true", help="只读查看死信（每条一行 JSON）后直接退出、不消费；不能与 --redrive-dead / --purge-dead 同用")
    ap.add_argument("--dead-limit", type=int, default=50, help="配合 --list-dead：最多列出多少条（默认 50，0 表示不限）")
    ap.add_argument("--dead-offset", type=int, default=0, help="配合 --list-dead：跳过最前面多少条（默认 0）")
    ap.add_argument("--stats", action="store_true", help="只读打印当前 topic 的队列统计（ready/inflight/dead）后直接退出、不消费")
    ap.add_argument(
        "--visibility-s", type=float, default=30.0, help="消息可见性超时秒数；处理中按 1/3 周期续租"
    )
    ap.add_argument(
        "--retry-backoff-s",
        type=float,
        default=0.0,
        help="失败重投的指数退避基数秒数（第 n 次失败等 base*2^(n-1)，封顶 300s；0 表示立即重投）",
    )
    args = ap.parse_args()
    if args.visibility_s <= 0:
        ap.error("--visibility-s 必须为正数")
    if args.retry_backoff_s < 0:
        ap.error("--retry-backoff-s 不能为负数")
    if args.redrive_delay_s < 0:
        ap.error("--redrive-delay-s 不能为负数")
    if args.dead_limit < 0:
        ap.error("--dead-limit 不能为负数")
    if args.dead_offset < 0:
        ap.error("--dead-offset 不能为负数")
    if args.list_dead and (args.redrive_dead or args.purge_dead):
        ap.error("--list-dead 是只读查看，不能与 --redrive-dead / --purge-dead 同用")
    if args.redrive_dead and args.purge_dead:
        ap.error("--redrive-dead 与 --purge-dead 不能同时使用")
    if args.stats and (args.list_dead or args.redrive_dead or args.purge_dead):
        ap.error("--stats 是只读查看，不能与 --list-dead / --redrive-dead / --purge-dead 同用")
    purge_ids: list[int] | None = None
    raw_ids = args.purge_dead_ids.strip()
    if raw_ids:
        if not all(part.isdigit() and int(part) > 0 for part in raw_ids.split(",")):
            ap.error("--purge-dead-ids 必须是逗号分隔的正整数")
        if args.list_dead or args.redrive_dead or args.purge_dead or args.stats:
            ap.error("--purge-dead-ids 不能与 --list-dead / --redrive-dead / --purge-dead / --stats 同用")
        purge_ids = [int(part) for part in raw_ids.split(",")]

    q = SQLiteQueue(args.queue)
    if args.stats:
        raw = q.stats(args.topic)
        print(
            json.dumps(
                {
                    "action": "stats",
                    "topic": args.topic,
                    "ready": raw.get("ready", 0),
                    "inflight": raw.get("inflight", 0),
                    "dead": raw.get("dead", 0),
                },
                ensure_ascii=False,
            )
        )
        q.close()
        return
    if args.list_dead:
        limit = None if args.dead_limit == 0 else args.dead_limit
        dead = q.dead_letters(args.topic, limit=limit, offset=args.dead_offset)
        for m in dead:
            print(
                json.dumps(
                    {
                        "action": "dead-letter",
                        "id": m.id,
                        "topic": m.topic,
                        "attempts": m.attempts,
                        "traceparent": m.traceparent(),
                        "payload": m.payload,
                    },
                    ensure_ascii=False,
                )
            )
        print(
            json.dumps(
                {
                    "action": "list-dead",
                    "topic": args.topic,
                    "count": len(dead),
                    "offset": args.dead_offset,
                    "limit": limit,
                },
                ensure_ascii=False,
            )
        )
        # 只读查看：列出后直接退出，不消费任何消息（不受 --max 影响）
        q.close()
        return
    if args.redrive_dead:
        n = q.redrive(args.topic, delay_s=args.redrive_delay_s)
        line: dict[str, Any] = {"action": "redrive-dead", "topic": args.topic, "count": n}
        if args.redrive_delay_s > 0:
            line["delay_s"] = args.redrive_delay_s
        print(json.dumps(line, ensure_ascii=False))
    if args.purge_dead:
        n = q.purge_dead(args.topic)
        print(json.dumps({"action": "purge-dead", "topic": args.topic, "count": n}, ensure_ascii=False))
    if purge_ids is not None:
        n = q.purge_dead(args.topic, ids=purge_ids)
        print(
            json.dumps(
                {"action": "purge-dead", "topic": args.topic, "count": n, "ids": purge_ids},
                ensure_ascii=False,
            )
        )
    stop_event = threading.Event()
    install_stop_handler(stop_event)
    handled = 0
    while handled < args.max and not stop_event.is_set():
        msg = q.consume(args.topic, visibility_s=args.visibility_s)
        if msg is None:
            break
        hb = VisibilityHeartbeat(q, msg.id, args.visibility_s, msg.attempts)
        hb.start()
        try:
            result = handle(
                msg,
                role=args.role,
                step=args.step,
                spans_path=Path(args.spans),
                queue=q,
                result_topic=args.result_topic,
            )
        finally:
            hb.stop()
        if result["error"] and msg.attempts < args.max_attempts:
            # 重投：头部不动，父 span 才能串上；退避基数 > 0 时按 attempts 指数延迟可见
            delay = retry_delay(msg.attempts, args.retry_backoff_s)
            q.nack(msg.id, requeue=True, delay_s=delay)
            print(
                json.dumps(
                    {"msg": msg.id, "action": "requeue", "delay_s": delay, **result},
                    ensure_ascii=False,
                )
            )
            continue
        if result["error"]:
            q.nack(msg.id, requeue=False)
            print(json.dumps({"msg": msg.id, "action": "dead", **result}, ensure_ascii=False))
        else:
            q.ack(msg.id)
            print(json.dumps({"msg": msg.id, "action": "ack", **result}, ensure_ascii=False))
        handled += 1
    if stop_event.is_set():
        print(json.dumps({"action": "stopped", "handled": handled}, ensure_ascii=False))
    q.close()


if __name__ == "__main__":
    sys.exit(main())