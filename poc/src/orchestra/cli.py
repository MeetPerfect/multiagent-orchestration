"""演示入口：python -m orchestra.cli

跑一个扇出-汇聚示例，打印每个子任务状态、总成本与 trace 摘要。
"""

from __future__ import annotations

import argparse
import asyncio
import json

from .agents import FakeAgent
from .budget import BudgetLimits
from .idempotency import NullResultStore, SqliteResultStore
from .ledger import LedgerConfig, TokenLedger, ledger_from_env
from .merger import merge_results
from .models import Subtask, SubtaskKind, TaskRun
from .orchestrator import Orchestrator, OrchestratorConfig
from .quota import QuotaExceeded
from .report import aggregate, to_prometheus
from .retry import RetryPolicy
from .tracing import SpanCollector


def build_scenario() -> list[Subtask]:
    return [
        Subtask(id="topo", kind=SubtaskKind.RESEARCH, input="拓扑范式", role="researcher"),
        Subtask(id="frameworks", kind=SubtaskKind.RESEARCH, input="框架对比", role="researcher"),
        Subtask(id="landing", kind=SubtaskKind.RESEARCH, input="生产落地", role="researcher"),
        Subtask(
            id="review",
            kind=SubtaskKind.VERIFY,
            input="交叉复核",
            role="reviewer",
            required=False,
        ),
    ]


async def main() -> None:
    parser = argparse.ArgumentParser(description="多智能体编排 PoC")
    parser.add_argument("--db", default=":memory:", help="幂等库路径，默认内存")
    parser.add_argument("--trace-out", default="", help="span 落盘 JSONL 路径")
    parser.add_argument("--runs", type=int, default=1, help="重复执行次数，验证幂等")
    parser.add_argument("--otel-endpoint", default="", help="OTLP/HTTP 地址，如 http://127.0.0.1:4318")
    parser.add_argument("--ledger", default=":memory:", help="token 账本路径，默认内存")
    parser.add_argument("--daily-tokens", type=int, default=0, help="日 token 上限；>0 才启用账本")
    parser.add_argument("--reserve-ratio", type=float, default=0.0, help="单次 run 预占比例")
    parser.add_argument(
        "--reservation-lease-s", type=float, default=3600.0, help="预占租约秒数（默认 3600）"
    )
    parser.add_argument("--prometheus", action="store_true", help="结束时输出 Prometheus 文本指标")
    args = parser.parse_args()
    if args.reservation_lease_s <= 0:
        parser.error("--reservation-lease-s 必须为正数")

    store = SqliteResultStore(args.db) if args.db != "none" else NullResultStore()
    ledger = (
        TokenLedger(
            args.ledger,
            LedgerConfig(
                daily_tokens=args.daily_tokens,
                reserve_ratio=args.reserve_ratio,
                reservation_lease_s=args.reservation_lease_s,
            ),
        )
        if args.daily_tokens > 0
        else ledger_from_env(args.ledger)
    )
    collector = SpanCollector(args.trace_out or None)
    orch = Orchestrator(
        agents={
            "researcher": FakeAgent(
                role="researcher",
                latency_s=0.15,
                tokens=420,
                claims={"并发收益": "有", "首选框架": "LangGraph"},
            ),
            "reviewer": FakeAgent(
                role="reviewer",
                latency_s=0.1,
                tokens=260,
                tool_calls=2,
                claims={"并发收益": "有", "首选框架": "CrewAI"},
            ),
        },
        store=store,
        config=OrchestratorConfig(
            limits=BudgetLimits(tokens=2_000, seconds=5.0, tool_calls=6),
            retry=RetryPolicy(max_attempts=3, initial_s=0.05, jitter=False),
        ),
        on_span=collector.on_event,
        ledger=ledger,
    )

    runs: list[TaskRun] = []
    for i in range(args.runs):
        # 每次 run 各开一条 trace：复用同一条的话，两次运行在 Collector 侧
        # 会挂成一条"内部互相穿插"的长 trace，没法按 run 下钻
        collector.begin_trace()
        try:
            run = await orch.run("demo-task", build_scenario())
        except QuotaExceeded as exc:
            print(f"\n=== run {i + 1} 被拒：日预算已耗尽（{exc.code}）===")
            break
        runs.append(run)
        print(f"\n=== run {i + 1} ===")
        print(json.dumps(run.summary(), ensure_ascii=False, indent=2))
        if ledger is not None:
            snap = ledger.snapshot("default")
            print(
                f"ledger: used={snap['used']} reserved={snap['reserved']} "
                f"limit={snap['limit']} available={snap['available']}"
            )

    if args.prometheus:
        print("\n=== prometheus ===")
        print(to_prometheus(aggregate(runs)), end="")

    if not runs:
        store.close()
        if ledger is not None:
            ledger.close()
        return

    run = runs[-1]
    report = merge_results(run.task_id, run.results)
    print("\n=== merge ===")
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))

    collector.root_span("orchestrator.fanout", {"agent_role": "orchestrator", "task_id": run.task_id})
    print("\n=== trace ===")
    print(json.dumps(collector.summary(), ensure_ascii=False, indent=2))

    if args.otel_endpoint:
        from .otel import export_otlp

        code = export_otlp(
            collector.spans,
            endpoint=args.otel_endpoint,
            extra_resource={"run.task_id": run.task_id},
        )
        print(f"\nOTLP 导出 {len(collector.spans)} span → HTTP {code}（trace {collector.trace_id}）")
    store.close()
    if ledger is not None:
        ledger.close()


def cli() -> None:
    """console script 入口：同步包装 async main。"""
    asyncio.run(main())


if __name__ == "__main__":
    cli()
