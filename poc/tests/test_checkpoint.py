"""断点续跑测试：崩溃后只重跑未完成分支。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.checkpoint import NullCheckpointStore, RunState, SqliteCheckpointStore
from orchestra.idempotency import NullResultStore
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig


class FlakyOnceAgent(FakeAgent):
    """第一次调用失败，之后成功——模拟进程崩在某个分支上。"""

    failed: ClassVar[set[str]] = set()

    async def run(self, subtask, budget):  # type: ignore[override]
        if subtask.id == "b" and subtask.id not in FlakyOnceAgent.failed:
            FlakyOnceAgent.failed.add(subtask.id)
            raise RuntimeError("模拟进程崩溃")
        return await super().run(subtask, budget)


def three() -> list[Subtask]:
    return [
        Subtask(id="a", kind=SubtaskKind.RESEARCH, input="甲", role="worker"),
        Subtask(id="b", kind=SubtaskKind.RESEARCH, input="乙", role="worker"),
        Subtask(id="c", kind=SubtaskKind.RESEARCH, input="丙", role="worker"),
    ]


class TestCheckpointStore(unittest.TestCase):
    def test_roundtrip(self):
        store = SqliteCheckpointStore()
        state = RunState(task_id="t1")
        store.put(state)
        loaded = store.get("t1")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.task_id, "t1")
        store.clear("t1")
        self.assertIsNone(store.get("t1"))

    def test_null_store(self):
        store = NullCheckpointStore()
        store.put(RunState("t"))
        self.assertIsNone(store.get("t"))


class TestResume(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FlakyOnceAgent.failed = set()

    async def test_resume_skips_completed_branches(self):
        checkpoint = SqliteCheckpointStore()

        class Counting(FakeAgent):
            calls: ClassVar[list[str]] = []

            async def run(self, subtask, budget):  # type: ignore[override]
                Counting.calls.append(subtask.id)
                return await super().run(subtask, budget)

        # 第一次：b 崩溃 → 整体失败，但 a、c 已落 checkpoint
        broken = Orchestrator(
            {"worker": Counting()},
            NullResultStore(),
            OrchestratorConfig(retry=None),
            checkpoints=checkpoint,
        )
        broken.agents = {"worker": FlakyOnceAgent()}
        run1 = await broken.run("t", three())
        self.assertEqual(run1.status, Status.FAILED)

        # 第二次：只应重跑 b
        Counting.calls = []
        fixed = Orchestrator(
            {"worker": Counting()}, NullResultStore(), OrchestratorConfig(), checkpoints=checkpoint
        )
        run2 = await fixed.run("t", three())

        self.assertEqual(run2.status, Status.OK)
        self.assertEqual(Counting.calls, ["b"], "已完成分支被重复执行")
        resumed = {r.subtask_id: r.resumed for r in run2.results}
        self.assertTrue(resumed["a"] and resumed["c"])
        self.assertFalse(resumed["b"])

    async def test_resumed_results_not_billed(self):
        checkpoint = SqliteCheckpointStore()
        store = NullResultStore()
        orch = Orchestrator(
            {"worker": FakeAgent(tokens=100)},
            store,
            OrchestratorConfig(),
            checkpoints=checkpoint,
        )
        first = await orch.run("t", three())
        self.assertEqual(first.total_tokens, 300)

        second = await orch.run("t", three())
        self.assertEqual(second.total_tokens, 0, "续跑不应重复计费")
        self.assertTrue(all(r.resumed for r in second.results))

    async def test_state_status_persisted(self):
        checkpoint = SqliteCheckpointStore()
        orch = Orchestrator(
            {"worker": FakeAgent()}, NullResultStore(), OrchestratorConfig(), checkpoints=checkpoint
        )
        await orch.run("t", three())
        self.assertEqual(checkpoint.get("t").status, "ok")

    async def test_failed_branch_not_marked_done(self):
        checkpoint = SqliteCheckpointStore()
        orch = Orchestrator(
            {"worker": FakeAgent(fatal=True)},
            NullResultStore(),
            OrchestratorConfig(),
            checkpoints=checkpoint,
        )
        await orch.run("t", three())
        self.assertEqual(checkpoint.get("t").completed, {})

    async def test_without_checkpoint_no_resume(self):
        class Counting(FakeAgent):
            calls = 0

            async def run(self, subtask, budget):  # type: ignore[override]
                Counting.calls += 1
                return await super().run(subtask, budget)

        orch = Orchestrator({"worker": Counting()}, NullResultStore(), OrchestratorConfig())
        await orch.run("t", three())
        await orch.run("t", three())
        self.assertEqual(Counting.calls, 6)


if __name__ == "__main__":
    unittest.main()