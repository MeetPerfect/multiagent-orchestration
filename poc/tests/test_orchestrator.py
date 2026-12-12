"""编排器核心判据测试：重跑一致、降级、失败、超时隔离。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.budget import BudgetLimits
from orchestra.errors import FatalError, RetryableError
from orchestra.idempotency import NullResultStore, SqliteResultStore
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.retry import RetryPolicy


def make_orch(agents, store, **cfg) -> Orchestrator:
    config = OrchestratorConfig(
        limits=cfg.pop("limits", BudgetLimits(tokens=5_000, seconds=2.0, tool_calls=5)),
        retry=cfg.pop("retry", RetryPolicy(max_attempts=3, initial_s=0.0, jitter=False)),
        **cfg,
    )
    return Orchestrator(agents, store, config)


def subtasks(n: int = 3, required: bool = True) -> list[Subtask]:
    return [
        Subtask(id=f"s{i}", kind=SubtaskKind.RESEARCH, input=f"topic-{i}", required=required)
        for i in range(n)
    ]


class TestFanOutGather(unittest.IsolatedAsyncioTestCase):
    async def test_success_all_branches(self):
        store = NullResultStore()
        orch = make_orch({"worker": FakeAgent()}, store)
        run = await orch.run("t1", subtasks(3))
        self.assertEqual(run.status, Status.OK)
        self.assertEqual(len(run.results), 3)
        self.assertTrue(all(r.status == Status.OK for r in run.results))
        self.assertEqual(run.total_tokens, 960)

    async def test_fanout_wall_time_is_slowest_not_sum(self):
        # 分支各 0.2s，3 个并行，总墙钟应接近 0.2s 而不是 0.6s
        orch = make_orch({"worker": FakeAgent(latency_s=0.2)}, NullResultStore())
        run = await orch.run("t1", subtasks(3))
        self.assertLess(run.wall_ms, 400, f"扇出未并行: {run.wall_ms}ms")

    async def test_repeat_10_times_same_result_no_side_effects(self):
        store = SqliteResultStore()

        class CountingAgent(FakeAgent):
            calls = 0

            async def run(self, subtask, budget):  # type: ignore[override]
                CountingAgent.calls += 1
                return await super().run(subtask, budget)

        orch = make_orch({"worker": CountingAgent()}, store)
        outs = [await orch.run("t1", subtasks(3)) for _ in range(10)]

        first = [r.summary for r in outs[0].results]
        for run in outs[1:]:
            self.assertEqual([r.summary for r in run.results], first)
        self.assertEqual(CountingAgent.calls, 3, "幂等失效：agent 被重复调用")
        self.assertEqual(store.count(), 3)

    async def test_cache_hit_marks_from_cache(self):
        store = SqliteResultStore()
        orch = make_orch({"worker": FakeAgent()}, store)
        await orch.run("t1", subtasks(2))
        run = await orch.run("t1", subtasks(2))
        self.assertTrue(all(r.from_cache for r in run.results))
        self.assertEqual(run.total_tokens, 0, "缓存命中不应再计 token")


class TestFailureModes(unittest.IsolatedAsyncioTestCase):
    async def test_optional_failure_degrades(self):
        orch = make_orch({"worker": FakeAgent(fatal=True)}, NullResultStore())
        run = await orch.run("t1", subtasks(2, required=False))
        self.assertEqual(run.status, Status.DEGRADED)
        self.assertTrue(run.degraded)

    async def test_required_failure_fails_whole_task(self):
        orch = make_orch({"worker": FakeAgent(fatal=True)}, NullResultStore())
        run = await orch.run("t1", subtasks(2, required=True))
        self.assertEqual(run.status, Status.FAILED)
        self.assertTrue(all(r.error_code == "INVALID_INPUT" for r in run.results))

    async def test_retry_then_success(self):
        orch = make_orch({"worker": FakeAgent(fail_times=2)}, NullResultStore())
        run = await orch.run("t1", subtasks(1))
        self.assertEqual(run.status, Status.OK)
        self.assertEqual(run.results[0].attempts, 3)

    async def test_fatal_not_retried(self):
        orch = make_orch({"worker": FakeAgent(fatal=True)}, NullResultStore())
        run = await orch.run("t1", subtasks(1))
        self.assertEqual(run.results[0].attempts, 0)
        self.assertEqual(run.status, Status.FAILED)

    async def test_hanging_branch_isolated(self):
        """一个分支挂死，其他分支仍返回；挂死分支标 TIMEOUT。"""
        orch = make_orch(
            {"worker": FakeAgent(), "slow": FakeAgent(hang_s=5.0)},
            NullResultStore(),
            limits=BudgetLimits(tokens=5_000, seconds=0.3, tool_calls=5),
        )
        sts = [
            Subtask(id="ok1", kind=SubtaskKind.RESEARCH, input="a", role="worker"),
            Subtask(id="slow1", kind=SubtaskKind.RESEARCH, input="b", role="slow", required=False),
            Subtask(id="ok2", kind=SubtaskKind.RESEARCH, input="c", role="worker"),
        ]
        run = await orch.run("t1", sts)
        statuses = {r.subtask_id: r.status for r in run.results}
        self.assertEqual(statuses["ok1"], Status.OK)
        self.assertEqual(statuses["ok2"], Status.OK)
        self.assertEqual(statuses["slow1"], Status.TIMEOUT)
        self.assertEqual(run.status, Status.DEGRADED)

    async def test_unknown_role_fails_fast(self):
        orch = make_orch({"worker": FakeAgent()}, NullResultStore())
        st = Subtask(id="x", kind=SubtaskKind.DRAFT, input="i", role="ghost")
        run = await orch.run("t1", [st])
        self.assertEqual(run.results[0].error_code, "UNKNOWN_ROLE")

    async def test_budget_exceeded_by_tokens(self):
        orch = make_orch(
            {"worker": FakeAgent(tokens=600)},
            NullResultStore(),
            limits=BudgetLimits(tokens=500, seconds=5.0, tool_calls=5),
        )
        run = await orch.run("t1", subtasks(1))
        self.assertEqual(run.results[0].status, Status.TIMEOUT)
        self.assertEqual(run.results[0].error_code, "BUDGET_TOKENS")

    async def test_budget_exceeded_by_tool_calls(self):
        orch = make_orch(
            {"worker": FakeAgent(tool_calls=9)},
            NullResultStore(),
            limits=BudgetLimits(tokens=5_000, seconds=5.0, tool_calls=3),
        )
        run = await orch.run("t1", subtasks(1))
        self.assertEqual(run.results[0].error_code, "BUDGET_TOOL_CALLS")



class TestIdempotencyRoleAndFailSpan(unittest.IsolatedAsyncioTestCase):
    async def test_same_input_different_role_does_not_share_cache(self):
        from orchestra.agents import FakeAgent
        from orchestra.idempotency import SqliteResultStore
        from orchestra.models import Subtask, SubtaskKind
        from orchestra.orchestrator import Orchestrator, OrchestratorConfig

        agents = {
            "researcher": FakeAgent(role="researcher", latency_s=0),
            "reviewer": FakeAgent(role="reviewer", latency_s=0),
        }
        orch = Orchestrator(agents, SqliteResultStore(), OrchestratorConfig())
        sts = [
            Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="同一个问题", role="researcher"),
            Subtask(id="s2", kind=SubtaskKind.RESEARCH, input="同一个问题", role="reviewer"),
        ]
        run = await orch.run("t", sts)
        self.assertEqual([r.subtask_id for r in run.results], ["s1", "s2"])
        self.assertFalse(any(r.from_cache for r in run.results))

    async def test_fail_span_carries_task_id(self):
        from orchestra.agents import FakeAgent
        from orchestra.idempotency import NullResultStore
        from orchestra.models import Subtask, SubtaskKind
        from orchestra.orchestrator import Orchestrator, OrchestratorConfig

        events = []
        orch = Orchestrator(
            {"worker": FakeAgent(role="worker", latency_s=0, fatal=True)},
            NullResultStore(),
            OrchestratorConfig(),
            on_span=events.append,
        )
        await orch.run("task-42", [Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="x")])
        fails = [e for e in events if e["event"] == "subtask_fail"]
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0]["task_id"], "task-42")

if __name__ == "__main__":
    unittest.main()