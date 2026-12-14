"""跨进程扇出演示：3 个真实子进程消费分片任务，验证 traceparent 全链路不断。

跑法：
    PYTHONPATH=src python3 examples/mq_demo.py --tasks 3

它做的事：
1. 主进程建 SpanCollector，投 3 条消息，每条头里带 traceparent
2. 起 3 个**独立进程**（python -m orchestra.worker）并发消费
3. 子进程处理完把结果投回 results topic，头里带子进程 span 作为父
4. 主进程读回结果与 spans，校验：同一条 trace、父子关系正确、无断链

判据不满足退出码 1，可以直接挂 CI 或当验收脚本用。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.mq import SQLiteQueue
from orchestra.tracing import SpanCollector, parse_traceparent, traceparent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=int, default=3)
    ap.add_argument("--work-s", type=float, default=0.2)
    ap.add_argument("--keep", action="store_true", help="保留中间文件便于排查")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="mq-demo-"))
    queue_path = str(tmp / "q.db")
    spans_path = str(tmp / "spans.jsonl")
    producer_path = str(tmp / "producer.jsonl")

    producer = SpanCollector(producer_path)
    queue = SQLiteQueue(queue_path)

    header = traceparent(producer.trace_id, producer.root_span_id)
    producer.on_event({"event": "dispatch", "span": "orchestrator.fanout", "tasks": args.tasks})

    task_ids = []
    for i in range(args.tasks):
        task_id = f"shard-{i + 1}"
        task_ids.append(task_id)
        queue.publish(
            "scan",
            {"task_id": task_id, "work_s": args.work_s},
            {"traceparent": header, "tracestate": "demo=1"},
        )
    print(f"已投 {args.tasks} 条，trace_id={producer.trace_id}")

    # 每条消息一个进程，真正并发
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    procs = []
    started = time.monotonic()
    for _ in range(args.tasks):
        cmd = [
            sys.executable, "-m", "orchestra.worker",
            "--queue", queue_path, "--topic", "scan", "--spans", spans_path,
            "--max", "1", "--result-topic", "results",
        ]
        procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    outputs = [p.communicate(timeout=120) for p in procs]
    wall_ms = int((time.monotonic() - started) * 1000)

    rc = 0
    for p, (out, err) in zip(procs, outputs):
        if p.returncode != 0:
            rc = 1
            print("worker 失败:", err.strip()[:300])

    child_spans = [json.loads(l) for l in Path(spans_path).read_text().splitlines() if l.strip()]
    results = []
    while True:
        msg = queue.consume("results")
        if msg is None:
            break
        results.append(msg)
        queue.ack(msg.id)

    checks = []
    checks.append(("子进程全部成功", rc == 0))
    checks.append(("每条消息都有 span", len(child_spans) == args.tasks))
    checks.append(("trace_id 全一致", {s["trace_id"] for s in child_spans} == {producer.trace_id}))
    checks.append(
        ("父 span 全部指向主进程", {s["parent_span_id"] for s in child_spans} == {producer.root_span_id})
    )
    checks.append(("结果消息已回传", len(results) == args.tasks))
    result_parents = {parse_traceparent(m.traceparent()).span_id for m in results if m.traceparent()}
    checks.append(("回传链路接回子 span", result_parents == {s["span_id"] for s in child_spans}))

    print(f"\n墙钟 {wall_ms}ms，单任务 {args.work_s}s × {args.tasks}（串行约 {int(args.work_s * args.tasks * 1000)}ms）")
    for name, ok in checks:
        print(f"  {'✅' if ok else '❌'} {name}")

    print("\n链路：")
    print(f"  orchestrator.fanout {producer.root_span_id} (trace {producer.trace_id[:8]}…)")
    for s in sorted(child_spans, key=lambda x: x["attributes"].get("task_id", "")):
        print(f"   └─ {s['name']} {s['span_id']} task={s['attributes'].get('task_id')} pid={s['attributes'].get('pid')}")

    queue.close()
    if not all(ok for _, ok in checks):
        return 1
    if not args.keep:
        for f in (queue_path, spans_path, producer_path):
            Path(f).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())