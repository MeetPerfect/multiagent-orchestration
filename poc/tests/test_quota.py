"""配额测试：在途上限、租户隔离、子任务数上限、排队与超时。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.idempotency import NullResultStore
from orchestra.models import Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.quota import QuotaConfig, QuotaExceeded, QuotaManager


class TestQuotaManager(unittest.IsolatedAsyncioTestCase):
    async def test_subtask_count_limit(self):
        q = QuotaManager(QuotaConfig(max_subtasks_per_task=2))
        q.check_subtask_count(2)
        with self.assertRaises(QuotaExceeded) as ctx:
            q.check_subtask_count(3)
        self.assertEqual(ctx.exception.code, "QUOTA_SUBTASKS")

    async def test_inflight_limit_rejects(self):
        q = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        async with q.slot("t"):
            self.assertEqual(q.inflight("t"), 1)
            with self.assertRaises(QuotaExceeded) as ctx:
                async with q.slot("t"):
                    pass
            self.assertEqual(ctx.exception.code, "QUOTA_INFLIGHT")
        self.assertEqual(q.inflight("t"), 0)

    async def test_tenants_isolated(self):
        q = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        async with q.slot("a"):
            async with q.slot("b"):
                self.assertEqual(q.inflight("a"), 1)
                self.assertEqual(q.inflight("b"), 1)

    async def test_slot_released_on_exception(self):
        q = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        with self.assertRaises(RuntimeError):
            async with q.slot("t"):
                raise RuntimeError("boom")
        self.assertEqual(q.inflight("t"), 0)
        async with q.slot("t"):
            pass

    async def test_wait_mode_queues(self):
        q = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        order: list[str] = []
        gate = asyncio.Event()

        async def holder():
            async with q.slot("t"):
                order.append("first")
                await gate.wait()

        task = asyncio.create_task(holder())
        await asyncio.sleep(0.01)

        async def waiter():
            async with q.slot("t", wait=True, timeout_s=1):
                order.append("second")

        w = asyncio.create_task(waiter())
        await asyncio.sleep(0.01)
        self.assertEqual(order, ["first"])
        gate.set()
        await asyncio.gather(task, w)
        self.assertEqual(order, ["first", "second"])

    async def test_wait_timeout(self):
        q = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        gate = asyncio.Event()

        async def holder():
            async with q.slot("t"):
                await gate.wait()

        task = asyncio.create_task(holder())
        await asyncio.sleep(0.01)
        with self.assertRaises(QuotaExceeded) as ctx:
            async with q.slot("t", wait=True, timeout_s=0.05):
                pass
        self.assertEqual(ctx.exception.code, "QUOTA_TIMEOUT")
        gate.set()
        await task

    async def test_tenant_cap(self):
        q = QuotaManager(QuotaConfig(max_tenants=2))
        async with q.slot("a"):
            pass
        async with q.slot("b"):
            pass
        with self.assertRaises(QuotaExceeded) as ctx:
            async with q.slot("c"):
                pass
        self.assertEqual(ctx.exception.code, "QUOTA_TENANTS")


class TestOrchestratorQuota(unittest.IsolatedAsyncioTestCase):
    def sts(self, n=2):
        return [
            Subtask(id=f"s{i}", kind=SubtaskKind.RESEARCH, input=f"q{i}", role="worker")
            for i in range(n)
        ]

    async def test_run_rejects_too_many_subtasks(self):
        orch = Orchestrator(
            {"worker": FakeAgent()},
            NullResultStore(),
            OrchestratorConfig(),
            quota=QuotaManager(QuotaConfig(max_subtasks_per_task=2)),
        )
        run = await orch.run("t", self.sts(2))
        self.assertEqual(len(run.results), 2)

        from orchestra.quota import QuotaExceeded

        with self.assertRaises(QuotaExceeded):
            await orch.run("t2", self.sts(3))

    async def test_run_respects_inflight_cap(self):
        quota = QuotaManager(QuotaConfig(max_inflight_per_tenant=1))
        orch = Orchestrator(
            {"worker": FakeAgent(latency_s=0.05)},
            NullResultStore(),
            OrchestratorConfig(),
            quota=quota,
        )

        async def one(i):
            return await orch.run(f"t{i}", self.sts(1), tenant="acme")

        results = await asyncio.gather(one(1), one(2), return_exceptions=True)
        # 第二个应该被拒，而不是排队成功
        self.assertTrue(any(isinstance(r, QuotaExceeded) for r in results))

    async def test_no_quota_no_limit(self):
        orch = Orchestrator({"worker": FakeAgent()}, NullResultStore(), OrchestratorConfig())
        run = await orch.run("t", self.sts(5))
        self.assertEqual(len(run.results), 5)


if __name__ == "__main__":
    unittest.main()