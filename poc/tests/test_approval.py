"""审批闸门测试：默认拒绝、放行、降级、审计记录。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.approval import (
    ApprovalRequest,
    AutoApprove,
    Decision,
    DenyAll,
    RecordingGate,
    request_approval,
)
from orchestra.idempotency import NullResultStore
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig


class CountingAgent(FakeAgent):
    calls = 0

    async def run(self, subtask, budget):  # type: ignore[override]
        CountingAgent.calls += 1
        return await super().run(subtask, budget)


def risky(required=True) -> list[Subtask]:
    return [
        Subtask(
            id="write",
            kind=SubtaskKind.DRAFT,
            input="写数据库",
            role="worker",
            required=required,
            requires_approval=True,
        )
    ]


class TestGatePrimitives(unittest.IsolatedAsyncioTestCase):
    def req(self) -> ApprovalRequest:
        return ApprovalRequest("t", "s", "draft", "worker", "写数据库")

    async def test_deny_all(self):
        d = await DenyAll().request(self.req())
        self.assertFalse(d.approved)

    async def test_auto_approve(self):
        d = await AutoApprove().request(self.req())
        self.assertTrue(d.approved)

    async def test_missing_gate_fails_closed(self):
        d = await request_approval(None, self.req())
        self.assertFalse(d.approved)
        self.assertIn("未配置", d.reason)

    async def test_gate_exception_fails_closed(self):
        class Broken:
            async def request(self, req):
                raise RuntimeError("审批服务挂了")

        d = await request_approval(Broken(), self.req())
        self.assertFalse(d.approved)
        self.assertIn("审批异常", d.reason)

    async def test_timeout_fails_closed(self):
        class Slow:
            async def request(self, req):
                import asyncio

                await asyncio.sleep(1)
                return Decision(True)

        d = await request_approval(Slow(), self.req(), timeout_s=0.05)
        self.assertFalse(d.approved)
        self.assertIn("超时", d.reason)

    async def test_recording_gate_logs(self):
        gate = RecordingGate(AutoApprove())
        await gate.request(self.req())
        self.assertEqual(len(gate.records), 1)
        self.assertTrue(gate.records[0][1].approved)

    async def test_recording_gate_without_inner_denies(self):
        gate = RecordingGate()
        d = await gate.request(self.req())
        self.assertFalse(d.approved)
        self.assertEqual(gate.records[0][1].operator, "fail-closed")


class TestOrchestratorApproval(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CountingAgent.calls = 0

    async def test_denied_blocks_agent(self):
        orch = Orchestrator(
            {"worker": CountingAgent()}, NullResultStore(), OrchestratorConfig(), gate=DenyAll()
        )
        run = await orch.run("t", risky())
        self.assertEqual(run.status, Status.FAILED)
        self.assertEqual(run.results[0].error_code, "APPROVAL_DENIED")
        self.assertEqual(CountingAgent.calls, 0, "审批未通过却调用了 agent")

    async def test_approved_runs(self):
        orch = Orchestrator(
            {"worker": CountingAgent()},
            NullResultStore(),
            OrchestratorConfig(),
            gate=AutoApprove(),
        )
        run = await orch.run("t", risky())
        self.assertEqual(run.status, Status.OK)
        self.assertEqual(CountingAgent.calls, 1)

    async def test_no_gate_denies_by_default(self):
        orch = Orchestrator({"worker": CountingAgent()}, NullResultStore(), OrchestratorConfig())
        run = await orch.run("t", risky())
        self.assertEqual(run.results[0].error_code, "APPROVAL_DENIED")

    async def test_optional_risky_denied_degrades(self):
        orch = Orchestrator(
            {"worker": CountingAgent()}, NullResultStore(), OrchestratorConfig(), gate=DenyAll()
        )
        run = await orch.run("t", risky(required=False))
        self.assertEqual(run.status, Status.DEGRADED)

    async def test_low_risk_subtask_not_gated(self):
        orch = Orchestrator(
            {"worker": CountingAgent()}, NullResultStore(), OrchestratorConfig(), gate=DenyAll()
        )
        st = Subtask(id="read", kind=SubtaskKind.RESEARCH, input="只读", role="worker")
        run = await orch.run("t", [st])
        self.assertEqual(run.status, Status.OK)

    async def test_denied_not_cached(self):
        """审批拒绝不应写入幂等库，否则补批后仍返回拒绝。"""
        from orchestra.idempotency import SqliteResultStore

        store = SqliteResultStore()
        orch = Orchestrator(
            {"worker": CountingAgent()}, store, OrchestratorConfig(), gate=DenyAll()
        )
        await orch.run("t", risky())
        self.assertEqual(store.count(), 0)


if __name__ == "__main__":
    unittest.main()