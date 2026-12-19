"""真实仓库分片排查：扇出 vs 单 agent，用真模型跑。

    export OPENAI_API_KEY=... OPENAI_BASE_URL=... OPENAI_MODEL=...
    PYTHONPATH=src python3 examples/live_scan.py --repo ../targets/SimCRUD --dry-run
    PYTHONPATH=src python3 examples/live_scan.py --repo ../targets/SimCRUD --shards 3

--dry-run 不调模型，只打印分片与 token 估算，用来先确认切分是否合理。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra import (
    BudgetLimits,
    Orchestrator,
    OrchestratorConfig,
    QuotaConfig,
    QuotaManager,
    RetryPolicy,
    SqliteCheckpointStore,
    Subtask,
    SubtaskKind,
    merge_results,
)
from orchestra.baseline import SingleAgentRunner
from orchestra.llm import LLMAgent, OpenAICompatClient
from orchestra.report import aggregate

CODE_EXT = {".go", ".java", ".py", ".ts", ".js"}
SKIP_DIRS = {".git", "node_modules", "vendor", "target", "dist", "build", "__pycache__"}
SKIP_SUFFIX = ("_test.go", ".pb.go", "_grpc.pb.go")

SYSTEM = """你是代码审查员。只输出 JSON，不要任何解释文字：
{"summary": "本片代码的问题概述，不超过150字",
 "findings": [{"key": "issue:<文件路径>:<行号>", "value": "<问题类型>: <一句话描述>", "confidence": 0~1}]}

要求：
- 只报你能在给定代码里直接指认的问题（并发竞争、错误未处理、资源泄漏、边界缺失、注入风险），不猜业务
- 同一条问题只出现一次，key 必须带文件路径与行号
- 没发现问题就返回空 findings，不要凑数"""

# prompt 版本：改 SYSTEM 或改下面 system_prompt 拼法时必须递增，
# 否则新 prompt 会命中旧结论的缓存
PROMPT_VERSION = "scan-v1"


@dataclass
class Shard:
    name: str
    files: list[Path] = field(default_factory=list)
    chars: int = 0

    def render(self, repo: Path, per_file_cap: int = 12_000) -> str:
        parts = []
        for f in self.files:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(text) > per_file_cap:
                text = text[:per_file_cap] + "\n... (已截断)"
            parts.append(f"=== {f.relative_to(repo)} ===\n{text}")
        return "\n\n".join(parts)


def collect(repo: Path) -> dict[str, list[Path]]:
    groups: dict[str, list[Path]] = {}
    for p in sorted(repo.rglob("*")):
        if not p.is_file() or p.suffix not in CODE_EXT:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.name.endswith(SKIP_SUFFIX):
            continue
        top = p.relative_to(repo).parts[0] if len(p.relative_to(repo).parts) > 1 else "."
        groups.setdefault(top, []).append(p)
    return groups


def split(repo: Path, n: int, char_budget: int) -> list[Shard]:
    """LPT 装箱：大文件优先塞进当前最轻的分片，保证各片体量接近。

    各片墙钟决定整体墙钟（扇出等于最慢分支），所以均衡比"目录内聚"更重要。
    """
    files = [f for group in collect(repo).values() for f in group]
    files.sort(key=lambda f: -f.stat().st_size)
    shards = [Shard(name=f"shard-{i + 1}") for i in range(n)]
    for f in files:
        target = min(shards, key=lambda s: s.chars)
        target.files.append(f)
        target.chars += f.stat().st_size

    for s in shards:
        s.files.sort()
    return shards


def estimate_tokens(text: str) -> int:
    return int(len(text) / 3.2)  # 中英混排经验值


async def run(args) -> int:
    repo = Path(args.repo).resolve()
    if not repo.exists():
        print(f"仓库不存在: {repo}")
        return 2

    shards = split(repo, args.shards, args.char_budget)
    print(f"仓库 {repo.name} → {len(shards)} 片")
    for s in shards:
        names = sorted({str(f.relative_to(repo)).split("/")[0] for f in s.files})
        body = s.render(repo)
        print(
            f"  {s.name:<28} 文件 {len(s.files):<3} 字符 {len(body):<7} "
            f"估算输入 token ≈{estimate_tokens(body):<6} 顶层: {','.join(names[:4])}"
        )
    total_chars = sum(len(s.render(repo)) for s in shards)
    print(f"  合计估算输入 token ≈{estimate_tokens('x' * total_chars)}（+ SYSTEM 提示词约 300/片）")

    if args.dry_run:
        print("\n--dry-run：不调用模型。确认分片合理后去掉该参数即可真跑。")
        return 0

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("缺少 OPENAI_API_KEY")
        return 2
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
    model = os.environ.get("OPENAI_MODEL", "gpt-5.4-mini")

    client = OpenAICompatClient(api_key=api_key, model=model, base_url=base_url, timeout=120)
    agents = {"scanner": LLMAgent(role="scanner", client=client, system_prompt=SYSTEM)}
    store = SqliteCheckpointStore(args.state)

    from orchestra.ledger import ledger_from_env

    ledger = ledger_from_env(args.ledger)
    if ledger is not None:
        snap = ledger.snapshot("local")
        print(
            f"  日预算: 已用 {snap['used']} 已预占 {snap['reserved']} / 上限 {snap['limit']}"
            f"（可用 {snap['available']}，{snap['day']}）"
        )

    # 设了 OTEL_EXPORT_ENDPOINT 就把 span 真导进 Collector（deploy/otelcol.yaml）
    collector = None
    otel_endpoint = os.environ.get("OTEL_EXPORT_ENDPOINT")
    if otel_endpoint:
        from orchestra.otel import export_otlp
        from orchestra.tracing import SpanCollector

        collector = SpanCollector()
        collector.begin_trace()  # 每次扫描一条独立 trace
        print(f"  链路导出: {otel_endpoint}（trace {collector.trace_id[:8]}…）")

    orch = Orchestrator(
        agents=agents,
        store=__import__("orchestra").NullResultStore(),
        config=OrchestratorConfig(
            limits=BudgetLimits(tokens=args.token_budget, seconds=args.timeout, tool_calls=0),
            retry=RetryPolicy(max_attempts=3, initial_s=2.0, factor=2.0, cap_s=20.0),
            model_id=model,
        ),
        checkpoints=store,
        quota=QuotaManager(QuotaConfig(max_inflight_per_tenant=args.concurrency)),
        ledger=ledger,
        on_span=collector.on_event if collector else None,
    )

    subtasks = []
    for s in shards:
        body = s.render(repo)
        subtasks.append(
            Subtask(
                id=s.name,
                kind=SubtaskKind.CODE_SCAN,
                input=f"仓库 {repo.name} 分片 {s.name}\n\n{body[: args.shard_cap]}",
                role="scanner",
                # 出处版本进幂等键：换模型或改 prompt 后旧缓存必须失效
                model_id=model,
                prompt_version=PROMPT_VERSION,
            )
        )

    started = time.monotonic()
    run_res = await orch.run(f"scan:{repo.name}", subtasks, tenant="local")
    fanout_wall = int((time.monotonic() - started) * 1000)

    print(f"\n=== 扇出结果（{len(subtasks)} 片）===")
    for r in run_res.results:
        print(f"  {r.subtask_id:<28}{r.status.value:<10}tokens={r.tokens:<6}{r.elapsed_ms}ms {r.error_code or ''}")
    print(f"  合计 token={run_res.total_tokens} 墙钟={fanout_wall}ms 状态={run_res.status.value}")

    if collector is not None:
        from orchestra.otel import export_otlp

        collector.root_span(
            "orchestrator.fanout",
            {"agent_role": "orchestrator", "run.task_id": f"scan:{repo.name}", "shards": len(agents)},
        )
        try:
            code = export_otlp(
                collector.spans,
                endpoint=otel_endpoint,
                extra_resource={"run.task_id": f"scan:{repo.name}", "gen_ai.model": model},
            )
            print(f"  链路已导出: {len(collector.spans)} span → HTTP {code}")
        except Exception as exc:  # noqa: BLE001 观测导出失败不能阻断主流程，须兜住任意异常
            print(f"  ⚠️ 链路导出失败（不影响扫描结果）: {exc}")

    report = merge_results(run_res.task_id, run_res.results)
    print(f"  归并：facts={len(report.facts)} 冲突={len(report.conflicts)} 未裁决={report.unresolved}")

    # 单 agent 对照：同一批分片串行做完
    # 大规模仓库下这一路会因上下文累积而指数变贵（12 片 ≈ 千万级 token），
    # 用 --no-single 跳过，只做扇出自身的规模测试
    single_run = None
    single_wall = 0
    if not args.no_single:
        single = SingleAgentRunner(
            LLMAgent(role="scanner", client=client, system_prompt=SYSTEM),
            limits=BudgetLimits(tokens=args.token_budget * 4, seconds=args.timeout * 4, tool_calls=0),
            context_overhead_tokens=800,
        )
        s_start = time.monotonic()
        single_run = await single.run(f"scan:{repo.name}", subtasks)
        single_wall = int((time.monotonic() - s_start) * 1000)
        print("\n=== 单 agent 结果 ===")
        print(f"  token={single_run.total_tokens} 墙钟={single_wall}ms 状态={single_run.status.value}")
    else:
        print("\n=== 单 agent 对照：已跳过（--no-single）===")

    if ledger is not None:
        snap = ledger.snapshot("local")
        print(
            f"\n=== 账本 ===\n  已用 {snap['used']} 已预占 {snap['reserved']} / 上限 {snap['limit']}"
            f"（可用 {snap['available']}）"
        )

    dash = aggregate([run_res]).to_dict()
    print("\n=== 看板 ===")
    print(json.dumps(dash, ensure_ascii=False, indent=2))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "repo": str(repo),
                "model": model,
                "shards": len(shards),
                "fanout": {"tokens": run_res.total_tokens, "wall_ms": fanout_wall,
                           "status": run_res.status.value, "results": [r.to_dict() for r in run_res.results]},
                "single": None if single_run is None else {
                    "tokens": single_run.total_tokens,
                    "wall_ms": single_wall,
                    "status": single_run.status.value,
                },
                "merged": report.to_dict(),
                "dashboard": dash,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n报告已写入 {out}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="真实仓库分片排查")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--shards", type=int, default=3)
    ap.add_argument("--char-budget", type=int, default=60_000)
    ap.add_argument("--shard-cap", type=int, default=120_000, help="单片送进模型的字符上限")
    ap.add_argument("--token-budget", type=int, default=60_000)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--state", default="scan_state.db")
    ap.add_argument("--out", default="reports/live-scan.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ledger", default="ledger.db", help="token 账本路径")
    ap.add_argument("--no-single", action="store_true", help="跳过单 agent 对照（大规模仓库时省成本）")
    args = ap.parse_args()
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()