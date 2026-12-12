"""接真实模型的示例（不会在 CI 跑）。

    export OPENAI_API_KEY=sk-...
    export OPENAI_BASE_URL=https://api.openai.com/v1   # 换兼容网关时改这里
    export OPENAI_MODEL=gpt-4o-mini
    PYTHONPATH=src python3 examples/live_run.py

编排层完全不知道背后是真模型：预算、重试、幂等、归并逻辑原样复用。
"""

from __future__ import annotations

import asyncio
import json
import os

from orchestra import (
    BudgetLimits,
    Orchestrator,
    OrchestratorConfig,
    RetryPolicy,
    SqliteResultStore,
    Subtask,
    SubtaskKind,
    merge_results,
)
from orchestra.llm import LLMAgent, OpenAICompatClient

SYSTEM = """你是多智能体编排项目的研究员。请只输出 JSON：
{"summary": "不超过120字的结论", "findings": [{"key": "结论名", "value": "结论值", "confidence": 0到1}]}
findings 里每个 key 用同一套命名，方便与其他分支对齐。"""


def build_agents() -> dict[str, LLMAgent]:
    client = OpenAICompatClient(
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
    )
    return {
        "researcher": LLMAgent(role="researcher", client=client, system_prompt=SYSTEM),
        "reviewer": LLMAgent(role="reviewer", client=client, system_prompt=SYSTEM),
    }


async def main() -> None:
    subtasks = [
        Subtask(id="topo", kind=SubtaskKind.RESEARCH, input="总结扇出-汇聚拓扑的失败模式", role="researcher"),
        Subtask(id="cost", kind=SubtaskKind.RESEARCH, input="总结多 agent 的成本失控点", role="researcher"),
        Subtask(id="review", kind=SubtaskKind.VERIFY, input="复核以上两条是否成立", role="reviewer", required=False),
    ]
    store = SqliteResultStore("live.db")
    orch = Orchestrator(
        agents=build_agents(),
        store=store,
        config=OrchestratorConfig(
            limits=BudgetLimits(tokens=4_000, seconds=60.0, tool_calls=4),
            retry=RetryPolicy(max_attempts=3, initial_s=1.0),
        ),
    )

    run = await orch.run("live-demo", subtasks)
    print(json.dumps(run.summary(), ensure_ascii=False, indent=2))
    print("\n=== merge ===")
    print(json.dumps(merge_results(run.task_id, run.results).to_dict(), ensure_ascii=False, indent=2))
    store.close()


if __name__ == "__main__":
    asyncio.run(main())