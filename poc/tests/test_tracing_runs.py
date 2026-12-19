"""tracing 判据：每 run 独立 trace、重试 attempt span、归并 span。

这三条直接决定"重试救回了多少""哪次 run 变慢了"能不能从 trace 里算出来。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.budget import BudgetLimits
from orchestra.idempotency import NullResultStore
from orchestra.models import Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.retry import RetryPolicy
from orchestra.tracing import SpanCollector, TraceContext


def subtasks(n: int = 2) -> list[Subtask]:
    return [Subtask(id=f"s{i}", kind=SubtaskKind.RESEARCH, input=f"q{i}") for i in range(n)]


def make_orch(collector: SpanCollector, model_id: str = "gpt-5.6") -> Orchestrator:
    return Orchestrator(
        {"worker": FakeAgent()},
        NullResultStore(),
        OrchestratorConfig(
            limits=BudgetLimits(tokens=5_000, seconds=2.0, tool_calls=5),
            retry=RetryPolicy(max_attempts=3, initial_s=0.0, jitter=False),
            model_id=model_id,
        ),
        on_span=collector.on_event,
    )


class TestPerRunTrace(unittest.IsolatedAsyncioTestCase):
    async def test_two_runs_get_different_trace_ids(self):
        collector = SpanCollector()
        orch = make_orch(collector)

        collector.begin_trace()
        first = collector.trace_id
        await orch.run("t1", subtasks())
        collector.root_span("orchestrator.fanout", {"task_id": "t1"})

        collector.begin_trace()
        second = collector.trace_id
        await orch.run("t2", subtasks())
        collector.root_span("orchestrator.fanout", {"task_id": "t2"})

        self.assertNotEqual(first, second)
        # 每个 span 的 trace_id 必须是它自己那次 run 的，不能串
        first_run = [s for s in collector.spans if s.attributes.get("task_id") == "t1"]
        second_run = [s for s in collector.spans if s.attributes.get("task_id") == "t2"]
        self.assertTrue(first_run and second_run)
        self.assertEqual({s.trace_id for s in first_run}, {first})
        self.assertEqual({s.trace_id for s in second_run}, {second})

    async def test_root_span_reemitted_after_new_trace(self):
        collector = SpanCollector()
        collector.begin_trace()
        self.assertIsNotNone(collector.root_span())
        # 上一轮的 root 已发过；开新 trace 后必须能再发一次，否则第二轮没有根
        collector.begin_trace()
        self.assertIsNotNone(collector.root_span())
        roots = [s for s in collector.spans if s.name == "orchestrator.fanout"]
        self.assertEqual(len(roots), 2)
        self.assertEqual(len({r.trace_id for r in roots}), 2)

    async def test_begin_trace_with_upstream_context(self):
        collector = SpanCollector()
        upstream = TraceContext(trace_id="a" * 32, span_id="b" * 16)
        collector.begin_trace(upstream)
        self.assertEqual(collector.trace_id, "a" * 32)
        self.assertEqual(collector.parent_span_id, "b" * 16)


class TestInstrumentedSpans(unittest.IsolatedAsyncioTestCase):
    async def test_merge_span_emitted(self):
        collector = SpanCollector()
        orch = make_orch(collector)
        collector.begin_trace()
        await orch.run("t1", subtasks(3))
        merges = [s for s in collector.spans if s.name == "orchestrator.merge"]
        self.assertEqual(len(merges), 1)
        attrs = merges[0].attributes
        self.assertEqual(attrs["subtasks"], 3)
        self.assertEqual(attrs["failed"], 0)
        self.assertGreaterEqual(attrs["wall_ms"], 0)
        self.assertEqual(attrs["model"], "gpt-5.6")

    async def test_agent_span_carries_model_and_attempts(self):
        collector = SpanCollector()
        orch = make_orch(collector)
        collector.begin_trace()
        await orch.run("t1", subtasks(1))
        agent_spans = [s for s in collector.spans if s.name.startswith("agent.")]
        self.assertTrue(agent_spans)
        self.assertEqual(agent_spans[0].attributes["model"], "gpt-5.6")
        self.assertEqual(agent_spans[0].attributes["attempts"], 1)

    async def test_retry_emits_attempt_span(self):
        """失败重试必须在 span 树里留下痕迹，否则"重试救回了多少"算不出来。"""
        collector = SpanCollector()
        orch = Orchestrator(
            {"worker": FakeAgent(fail_times=2)},
            NullResultStore(),
            OrchestratorConfig(
                limits=BudgetLimits(tokens=5_000, seconds=2.0, tool_calls=5),
                retry=RetryPolicy(max_attempts=4, initial_s=0.0, jitter=False),
            ),
            on_span=collector.on_event,
        )
        collector.begin_trace()
        run = await orch.run("t1", subtasks(1))
        self.assertEqual(run.results[0].attempts, 3)
        attempts = [s for s in collector.spans if s.name.endswith(".attempt")]
        self.assertEqual(len(attempts), 2)
        self.assertEqual([s.attributes["attempt"] for s in attempts], [1, 2])
        self.assertTrue(all(s.attributes["retryable"] for s in attempts))


if __name__ == "__main__":
    unittest.main()
