"""真实模型 golden 回放：不联网，用录制下来的模型原文校验整条编排链路。

价值在于把"真实输出"固定成可回归的资产：
模型今天说这 10 个问题，明天换提示词、改归并、调预算，答案不该悄悄变少。

用法：
    PYTHONPATH=src python3 -m orchestra.live_replay
    PYTHONPATH=src python3 -m orchestra.live_replay --repo SimCRUD --verbose

判据（任一不满足退出码 1，可直接挂 CI）：
- 每片状态 ok，且 token 与录制时一致（证明 usage 记账没丢）
- 每片应有的关键结论 key 全部出现在归并结果里（证明没被解析/去重/裁决吃掉）
- 冲突数为 0（同一处缺陷被两片各报一遍才算冲突，当前切分不应产生）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agents import AgentOutput
from .budget import BudgetLimits
from .idempotency import NullResultStore
from .llm import parse_structured
from .merger import merge_results
from .models import Subtask, SubtaskKind
from .orchestrator import Orchestrator, OrchestratorConfig
from .regression import Case, load_cases
from .retry import RetryPolicy

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
RECORDINGS = FIXTURES / "live-recordings"
LIVE_CASES = FIXTURES / "live-cases.json"


@dataclass
class Recording:
    repo: str
    shard: str
    model: str
    response: str
    total_tokens: int
    elapsed_ms: int
    files: list[str] = field(default_factory=list)


def load_recordings(repo: str | None = None) -> dict[str, Recording]:
    out: dict[str, Recording] = {}
    for path in sorted(RECORDINGS.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if repo and raw["repo"] != repo:
            continue
        usage = raw.get("usage") or {}
        out[raw["shard"]] = Recording(
            repo=raw["repo"],
            shard=raw["shard"],
            model=raw.get("model", ""),
            response=raw.get("response", ""),
            total_tokens=int(usage.get("total_tokens") or 0),
            elapsed_ms=int(raw.get("elapsed_ms") or 0),
            files=raw.get("files") or [],
        )
    return out


def load_expectations() -> dict[str, dict[str, Any]]:
    return json.loads(LIVE_CASES.read_text(encoding="utf-8"))


class RecordedAgent:
    """把录制好的模型原文当成本次调用结果，不打网络。"""

    def __init__(self, recordings: dict[str, Recording], role: str = "scanner") -> None:
        self.recordings = recordings
        self.role = role
        self.calls: list[str] = []

    async def run(self, subtask: Subtask, budget) -> AgentOutput:  # type: ignore[no-untyped-def]
        rec = self.recordings.get(subtask.id)
        if rec is None:
            raise KeyError(f"缺少录制: {subtask.id}")
        self.calls.append(subtask.id)
        summary, findings = parse_structured(rec.response)
        budget.consume_tokens(rec.total_tokens)
        return AgentOutput(text=summary, tokens=rec.total_tokens, tool_calls=0, findings=findings)


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


async def replay(repo: str) -> tuple[list[Check], dict[str, Any]]:
    recordings = load_recordings(repo)
    expectations = load_expectations().get(repo)
    checks: list[Check] = []

    if not recordings:
        return [Check("录制存在", False, f"{RECORDINGS} 下没有 {repo} 的录制")], {}
    if not expectations:
        return [Check("期望存在", False, f"{LIVE_CASES.name} 里没有 {repo} 的期望结论")], {}

    subtasks = [
        Subtask(
            id=shard,
            kind=SubtaskKind.CODE_SCAN,
            input=f"仓库 {repo} 分片 {shard}",
            role="scanner",
        )
        for shard in sorted(recordings)
    ]
    agent = RecordedAgent(recordings)
    orch = Orchestrator(
        agents={"scanner": agent},
        store=NullResultStore(),
        config=OrchestratorConfig(
            limits=BudgetLimits(tokens=200_000, seconds=600, tool_calls=0),
            retry=RetryPolicy(max_attempts=2, initial_s=0.0, jitter=False),
        ),
    )
    run = await orch.run(f"replay:{repo}", subtasks)
    report = merge_results(run.task_id, run.results)

    for res in run.results:
        rec = recordings[res.subtask_id]
        checks.append(Check(f"{res.subtask_id} 状态", res.status.value == "ok", res.status.value))
        checks.append(
            Check(
                f"{res.subtask_id} token 记账",
                res.tokens == rec.total_tokens,
                f"{res.tokens} vs 录制 {rec.total_tokens}",
            )
        )

    merged_keys = set(report.facts)
    for shard, expected in expectations["shards"].items():
        missing = [k for k in expected["keys"] if k not in merged_keys]
        checks.append(
            Check(
                f"{shard} 关键结论保留",
                not missing,
                "缺失: " + ", ".join(missing) if missing else f"{len(expected['keys'])} 条全在",
            )
        )

    checks.append(
        Check(
            "归并事实数",
            len(report.facts) >= expectations["min_facts"],
            f"{len(report.facts)} >= {expectations['min_facts']}",
        )
    )
    checks.append(Check("冲突数", len(report.conflicts) == 0, f"{len(report.conflicts)}"))

    summary = {
        "repo": repo,
        "shards": len(recordings),
        "facts": len(report.facts),
        "conflicts": len(report.conflicts),
        "tokens": run.total_tokens,
        "model": sorted({r.model for r in recordings.values()}),
    }
    return checks, summary


async def main_async(args) -> int:
    repos = args.repo or list(load_expectations())
    all_ok = True
    for repo in repos:
        checks, summary = await replay(repo)
        print(f"\n=== golden 回放：{repo} ===")
        for c in checks:
            mark = "✅" if c.ok else "❌"
            line = f"  {mark} {c.name}"
            if not c.ok or args.verbose:
                line += f"  ({c.detail})"
            print(line)
            all_ok = all_ok and c.ok
        if summary:
            print(
                f"  汇总: {summary['shards']} 片 / {summary['facts']} 条事实 / "
                f"{summary['conflicts']} 冲突 / {summary['tokens']} token / {','.join(summary['model'])}"
            )
    return 0 if all_ok else 1


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", help="只回放指定仓库，默认全部")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()