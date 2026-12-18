"""端到端验收：桩模型 + 工具 + 凭证 + 审批 + 续跑 + 归并 + 看板。

这一条用例的作用是保证各层能真正串起来——单测都过但集成不通是多 agent
项目最常见的翻车方式。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.approval import AutoApprove, DenyAll, RecordingGate
from orchestra.budget import BudgetLimits
from orchestra.checkpoint import SqliteCheckpointStore
from orchestra.credentials import CredentialBroker
from orchestra.idempotency import SqliteResultStore
from orchestra.llm import LLMAgent, OpenAICompatClient
from orchestra.merger import merge_results
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.report import aggregate
from orchestra.retry import RetryPolicy
from orchestra.tools import FunctionTool, ToolBox, ToolPolicy, ToolSpec


def model_transport(payloads: dict[str, dict]):
    """按输入内容返回不同 JSON，模拟不同分支拿到不同结论。"""

    def transport(url, headers, body, timeout):
        req = json.loads(body)
        user = req["messages"][-1]["content"]
        for key, payload in payloads.items():
            if key in user:
                content = json.dumps(payload, ensure_ascii=False)
                return 200, json.dumps(
                    {
                        "choices": [{"message": {"content": content}}],
                        "usage": {"total_tokens": 200},
                    }
                ).encode()
        return 200, json.dumps(
            {
                "choices": [{"message": {"content": json.dumps({"summary": "默认", "findings": []})}}],
                "usage": {"total_tokens": 100},
            }
        ).encode()

    return transport


def build_stack(transport, *, gate=None):
    broker = CredentialBroker()
    registry = {
        "search": FunctionTool(
            ToolSpec("search", scope="docs:read", description="检索"),
            lambda args: _async(f"检索命中：{args.get('q')}"),
        )
    }
    client = OpenAICompatClient(api_key="k", model="stub", transport=transport)
    agents = {
        "researcher": LLMAgent(role="researcher", client=client, system_prompt="你是研究员"),
        "writer": LLMAgent(role="writer", client=client, system_prompt="你是写手"),
    }
    store = SqliteResultStore()
    checkpoint = SqliteCheckpointStore()
    orch = Orchestrator(
        agents,
        store,
        OrchestratorConfig(
            limits=BudgetLimits(tokens=2_000, seconds=5.0, tool_calls=4),
            retry=RetryPolicy(max_attempts=2, initial_s=0.0, jitter=False),
        ),
        gate=gate,
        checkpoints=checkpoint,
    )
    return orch, broker, registry, store, checkpoint


async def _async(value):
    return value


class TestEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def test_full_chain(self):
        transport = model_transport(
            {
                "甲": {"summary": "甲分支结论", "findings": [{"key": "首选框架", "value": "LangGraph", "confidence": 0.9}]},
                "乙": {"summary": "乙分支结论", "findings": [{"key": "首选框架", "value": "CrewAI", "confidence": 0.4}]},
                "落库": {"summary": "已写入", "findings": []},
            }
        )
        gate = RecordingGate(AutoApprove())
        orch, _broker, _registry, store, checkpoint = build_stack(transport, gate=gate)

        subtasks = [
            Subtask(id="a", kind=SubtaskKind.RESEARCH, input="甲方向", role="researcher"),
            Subtask(id="b", kind=SubtaskKind.RESEARCH, input="乙方向", role="researcher"),
            Subtask(
                id="c",
                kind=SubtaskKind.DRAFT,
                input="落库",
                role="writer",
                requires_approval=True,
            ),
        ]
        run = await orch.run("e2e", subtasks)

        # 1. 编排：三条全成功，审批只对高危那条触发
        self.assertEqual(run.status, Status.OK)
        self.assertEqual([r.status for r in run.results], [Status.OK] * 3)
        self.assertEqual(len(gate.records), 1)
        self.assertEqual(gate.records[0][0].subtask_id, "c")

        # 2. 成本：三条各 200 token（桩固定），真实消耗都要计入
        self.assertEqual(run.total_tokens, 600)

        # 3. 归并：冲突按置信度裁决到 LangGraph
        report = merge_results(run.task_id, run.results)
        self.assertEqual(report.facts["首选框架"], "LangGraph")
        self.assertEqual(report.unresolved, [])

        # 4. 看板
        dash = aggregate([run], [report]).to_dict()
        self.assertEqual(dash["runs"], 1)
        self.assertEqual(dash["failure_rate"], 0.0)
        self.assertEqual(dash["conflict_rate"], 1.0)

        # 5. 续跑：同 task_id 再跑，全部 resumed，不再计费
        again = await orch.run("e2e", subtasks)
        self.assertTrue(all(r.resumed for r in again.results))
        self.assertEqual(again.total_tokens, 0)
        self.assertEqual(len(gate.records), 1, "续跑不应重新走审批")

        # 6. 状态落盘
        state = checkpoint.get("e2e")
        self.assertEqual(state.status, "ok")
        self.assertEqual(len(state.completed), 3)
        store.close()
        checkpoint.close()

    async def test_denied_blocks_high_risk_branch(self):
        transport = model_transport({"甲": {"summary": "ok", "findings": []}})
        orch, *_ = build_stack(transport, gate=DenyAll())
        subtasks = [
            Subtask(id="a", kind=SubtaskKind.RESEARCH, input="甲", role="researcher"),
            Subtask(
                id="c", kind=SubtaskKind.DRAFT, input="落库", role="writer", requires_approval=True
            ),
        ]
        run = await orch.run("deny", subtasks)
        self.assertEqual(run.status, Status.FAILED)
        self.assertEqual(run.results[1].error_code, "APPROVAL_DENIED")
        self.assertEqual(run.results[0].status, Status.OK, "低危分支不应被审批拒绝拖累")

    async def test_toolbox_still_enforces_policy(self):
        transport = model_transport({"甲": {"summary": "ok", "findings": []}})
        _orch, broker, registry, _store, _ = build_stack(transport)
        cred = broker.issue(task_id="t", role="researcher", scopes={"docs:read"})
        policy = ToolPolicy({"researcher": {"search"}})
        box = ToolBox(
            role="researcher",
            task_id="t",
            registry=registry,
            policy=policy,
            broker=broker,
            credential=cred,
            budget=__import__("orchestra").Budget(),
        )
        out = await box.call("search", {"q": "多智能体"})
        self.assertIn("检索命中", out.content)
        self.assertFalse(out.trusted)


if __name__ == "__main__":
    unittest.main()