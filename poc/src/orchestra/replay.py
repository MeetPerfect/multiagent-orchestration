"""回放 CLI：批量跑 fixtures，对比单 agent 基线与扇出-汇聚。

用法：
    PYTHONPATH=src python3 -m orchestra.replay --update-baseline
    PYTHONPATH=src python3 -m orchestra.replay          # 与快照比对，回退则退出码 1
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .agents import FakeAgent
from .baseline import SingleAgentRunner
from .budget import BudgetLimits
from .idempotency import NullResultStore
from .models import SubtaskKind
from .orchestrator import Orchestrator, OrchestratorConfig
from .merger import merge_results
from .report import Dashboard, aggregate, render
from .regression import (
    Case,
    SuiteMetrics,
    compare,
    load_baseline,
    load_cases,
    save_baseline,
    score_case,
)
from .retry import RetryPolicy
from .tracing import SpanCollector

AGENT_PROFILE = {
    # role: (tokens, latency, tool_calls)
    "researcher": (420, 0.12, 1),
    "coder": (560, 0.15, 2),
    "reviewer": (260, 0.10, 2),
    "worker": (320, 0.10, 1),
}


def build_agents(extra: dict[str, FakeAgent] | None = None) -> dict[str, FakeAgent]:
    agents = {
        role: FakeAgent(role=role, tokens=t, latency_s=lat, tool_calls=tc)
        for role, (t, lat, tc) in AGENT_PROFILE.items()
    }
    if extra:
        agents.update(extra)
    return agents


def make_orchestrator(**overrides) -> Orchestrator:
    limits = overrides.pop("limits", BudgetLimits(tokens=8_000, seconds=2.0, tool_calls=12))
    return Orchestrator(
        agents=overrides.pop("agents", build_agents()),
        store=overrides.pop("store", NullResultStore()),
        config=OrchestratorConfig(
            limits=limits,
            retry=RetryPolicy(max_attempts=3, initial_s=0.0, jitter=False),
        ),
    )


async def run_suite(cases: list[Case], variant: str) -> tuple[SuiteMetrics, Dashboard]:
    metrics = SuiteMetrics(variant=variant)
    runs = []
    reports = []
    for case in cases:
        agents = build_agents()
        for role, fault in case.faults.items():
            base = agents.get(role) or FakeAgent(role=role)
            agents[role] = FakeAgent(
                role=role,
                tokens=base.tokens,
                latency_s=base.latency_s,
                tool_calls=base.tool_calls,
                **fault,
            )

        defaults = dict(tokens=8_000, seconds=2.0, tool_calls=12)
        defaults.update(case.limits)
        limits = BudgetLimits(**defaults)

        if variant == "fanout":
            orch = make_orchestrator(agents=agents, limits=limits)
            run = await orch.run(case.id, case.subtasks)
        else:
            # 单 agent 变体把所有 role 的故障合并到同一个 agent 上：
            # 一个上下文里遇到瞬时错误或挂死，整条链一起受影响
            merged: dict[str, float] = {}
            for fault in case.faults.values():
                merged.update(fault)
            base = build_agents()["worker"]
            single = FakeAgent(
                role="worker",
                tokens=base.tokens,
                latency_s=base.latency_s,
                tool_calls=base.tool_calls,
                **merged,
            )
            runner = SingleAgentRunner(
                single,
                context_overhead_tokens=120,
                limits=BudgetLimits(
                    tokens=defaults["tokens"],
                    seconds=defaults["seconds"],
                    tool_calls=defaults["tool_calls"],
                ),
            )
            run = await runner.run(case.id, case.subtasks)
        metrics.cases.append(score_case(case, run))
        runs.append(run)
        reports.append(merge_results(case.id, run.results))
    return metrics, aggregate(runs, reports)


def print_table(metrics: SuiteMetrics) -> None:
    print(f"\n[{metrics.variant}] 成功率 {metrics.success_rate:.0%} · "
          f"覆盖率 {metrics.avg_coverage:.0%} · token {metrics.total_tokens} · "
          f"墙钟 {metrics.total_wall_ms}ms")
    print(f"  {'case':<16}{'状态':<10}{'覆盖率':<8}{'token':<8}{'墙钟ms':<8}")
    for c in metrics.cases:
        print(f"  {c.case_id:<16}{c.status:<10}{c.keyword_coverage:<8.0%}"
              f"{c.tokens:<8}{c.wall_ms:<8}")


async def main() -> int:
    parser = argparse.ArgumentParser(description="回归回放")
    parser.add_argument("--fixtures", default="fixtures/regression.jsonl")
    parser.add_argument("--baseline", default="fixtures/baseline.json")
    parser.add_argument("--variant", choices=["fanout", "single", "both"], default="both")
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument("--trace-out", default="")
    args = parser.parse_args()

    cases = load_cases(args.fixtures)
    variants = ["fanout", "single"] if args.variant == "both" else [args.variant]

    results = {}
    for v in variants:
        m, dash = await run_suite(cases, v)
        print_table(m)
        print(f"  → {render(dash)}")
        results[v] = m

    # 扇出 vs 单 agent 的直接对比
    if len(results) == 2:
        f, s = results["fanout"], results["single"]
        token_delta = (f.total_tokens - s.total_tokens) / (s.total_tokens or 1)
        wall_delta = (f.total_wall_ms - s.total_wall_ms) / (s.total_wall_ms or 1)
        print("\n=== 扇出相对单 agent ===")
        print(f"  token {token_delta:+.1%} · 墙钟 {wall_delta:+.1%} · "
              f"覆盖率 {f.avg_coverage - s.avg_coverage:+.0%}")

    current = results["fanout"]
    if args.update_baseline:
        save_baseline(args.baseline, current)
        print(f"\n基线已更新: {args.baseline}")
        return 0

    base = load_baseline(args.baseline)
    if base is None:
        print(f"\n未找到基线 {args.baseline}，先跑 --update-baseline")
        return 0

    problems = compare(current, base)
    if problems:
        print("\n❌ 检测到回退：")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\n✅ 无回退")
    return 0


def cli() -> None:
    sys.exit(asyncio.run(main()))


if __name__ == "__main__":
    cli()