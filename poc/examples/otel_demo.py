"""OTel Collector 端到端联调：本地 span → OTLP → Collector → 落盘 → 断言。

跑法：
    # 1) 起 Collector（首次会下载，见 deploy/README）
    cd poc && ../tools/otelcol/otelcol-contrib --config deploy/otelcol.yaml &
    # 2) 造一条 4 层链路并导出
    PYTHONPATH=src python3 examples/otel_demo.py

验证的不是"HTTP 200"，而是 Collector 解析后**重新序列化**出来的 span：
trace_id、parent 关系、服务名都对得上，才算真通了。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.otel import export_otlp
from orchestra.tracing import Span, _span_id, _trace_id


def build_trace() -> list[Span]:
    """根 → 3 个子任务 → 其中 1 个再挂 2 个孙节点，覆盖多层父子关系。"""
    trace = _trace_id()
    root = Span(name="orchestrator.fanout", trace_id=trace, span_id=_span_id(), parent_span_id=None, start_ns=time.time_ns())
    root.attributes.update({"agent_role": "orchestrator", "task_id": "otel-demo", "subtasks": 3})
    children = []
    for i in range(3):
        child = Span(
            name=f"agent.scanner.shard-{i + 1}",
            trace_id=trace,
            span_id=_span_id(),
            parent_span_id=root.span_id,
            start_ns=root.start_ns + 1_000_000,
        )
        child.attributes.update(
            {"agent_role": "scanner", "task_id": "otel-demo", "token_usage": 1000 * (i + 1), "status": "ok"}
        )
        children.append(child)
    grandchildren = []
    for j in range(2):
        gc = Span(
            name=f"agent.merger.vote-{j + 1}",
            trace_id=trace,
            span_id=_span_id(),
            parent_span_id=children[0].span_id,
            start_ns=root.start_ns + 2_000_000,
        )
        gc.attributes.update({"agent_role": "merger", "task_id": "otel-demo", "status": "ok"})
        grandchildren.append(gc)
    root.end_ns = root.start_ns + 50_000_000
    for c in children:
        c.end_ns = c.start_ns + 10_000_000
    for g in grandchildren:
        g.end_ns = g.start_ns + 3_000_000
    return [root, *children, *grandchildren]


def read_collector_spans(path: Path) -> list[dict]:
    if not path.exists():
        return []
    spans: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        for rs in payload.get("resourceSpans", []):
            service = ""
            for a in rs.get("resource", {}).get("attributes", []):
                if a.get("key") == "service.name":
                    service = a.get("value", {}).get("stringValue", "")
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    spans.append({"service": service, **sp})
    return spans


def wait_for_spans(path: Path, expect: int, timeout_s: float = 10.0) -> list[dict]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        spans = read_collector_spans(path)
        if len(spans) >= expect:
            return spans
        time.sleep(0.2)
    return read_collector_spans(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="http://127.0.0.1:4318")
    ap.add_argument("--file", default="out/spans.json", help="Collector file exporter 的落盘路径")
    args = ap.parse_args()

    local = build_trace()
    trace_id = local[0].trace_id
    print(f"本地 span {len(local)} 个，trace_id={trace_id}")

    try:
        status = export_otlp(local, endpoint=args.endpoint)
    except Exception as exc:  # noqa: BLE001 demo 入口兜底，任意导出失败都只提示不抛栈
        print(f"❌ 导出失败：{exc}")
        print("   先起 Collector：../tools/otelcol/otelcol-contrib --config deploy/otelcol.yaml")
        return 1
    print(f"OTLP 导出 HTTP {status}")

    received = wait_for_spans(Path(args.file), len(local))
    mine = [s for s in received if s.get("traceId") == trace_id]

    checks = [
        ("Collector 收到全部 span", len(mine) == len(local)),
        ("trace_id 一致", {s["traceId"] for s in mine} == {trace_id}),
        ("service.name 正确", {s.get("service") for s in mine} == {"estuary-orchestra"}),
        ("span 名称一致", {s["name"] for s in mine} == {s.name for s in local}),
        (
            "父子关系一致",
            {(s["spanId"], s.get("parentSpanId", "")) for s in mine}
            == {(s.span_id, s.parent_span_id or "") for s in local},
        ),
        ("根 span 无 parentSpanId", all("parentSpanId" not in s or not s.get("parentSpanId") for s in mine if s["name"] == "orchestrator.fanout")),
    ]

    print(f"\nCollector 落盘命中 {len(mine)}/{len(local)} 个 span")
    for name, ok in checks:
        print(f"  {'✅' if ok else '❌'} {name}")

    print("\n链路（Collector 侧）：")
    depth = {s["spanId"]: 0 for s in mine}
    parent = {s["spanId"]: s.get("parentSpanId") for s in mine}
    for sid in depth:
        d, p = 0, parent.get(sid)
        while p and p in depth:
            d += 1
            p = parent.get(p)
        depth[sid] = d
    for s in sorted(mine, key=lambda x: depth.get(x["spanId"], 0)):
        print(f"  {'  ' * depth[s['spanId']]}└─ {s['name']}  {s['spanId'][:8]}…  服务={s.get('service')}")

    return 0 if all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())