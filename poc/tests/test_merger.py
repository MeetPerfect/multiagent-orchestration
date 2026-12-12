"""冲突裁决测试：多数票、置信度加权、平票不裁决。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.merger import merge_results, TIE_MARGIN
from orchestra.models import Status, SubtaskResult


def res(sid: str, *findings: tuple[str, str, float], status=Status.OK) -> SubtaskResult:
    return SubtaskResult(
        subtask_id=sid,
        status=status,
        summary=f"summary-{sid}",
        findings=[
            {"key": k, "value": v, "confidence": c} for k, v, c in findings
        ],
    )


class TestMerge(unittest.TestCase):
    def test_single_source_passes_through(self):
        report = merge_results("t", [res("a", ("port", "8080", 1.0))])
        self.assertEqual(report.facts, {"port": "8080"})
        self.assertEqual(report.conflicts, [])
        self.assertFalse(report.degraded)

    def test_agreeing_sources_no_conflict(self):
        report = merge_results(
            "t",
            [res("a", ("port", "8080", 1.0)), res("b", ("port", "8080", 0.9))],
        )
        self.assertEqual(report.facts["port"], "8080")
        self.assertEqual(report.conflicts, [])

    def test_majority_wins(self):
        report = merge_results(
            "t",
            [
                res("a", ("db", "postgres", 0.8)),
                res("b", ("db", "postgres", 0.8)),
                res("c", ("db", "mysql", 0.9)),
            ],
        )
        self.assertEqual(report.facts["db"], "postgres")
        self.assertTrue(report.conflicts[0].resolved)
        self.assertEqual(report.unresolved, [])

    def test_confidence_can_flip_majority(self):
        # 一票高置信度压过两票低置信度
        report = merge_results(
            "t",
            [
                res("a", ("k", "low", 0.2)),
                res("b", ("k", "low", 0.2)),
                res("c", ("k", "high", 0.9)),
            ],
        )
        self.assertEqual(report.facts["k"], "high")

    def test_tie_is_unresolved_and_degraded(self):
        report = merge_results(
            "t",
            [res("a", ("k", "x", 1.0)), res("b", ("k", "y", 1.0))],
        )
        self.assertNotIn("k", report.facts)
        self.assertEqual(report.unresolved, ["k"])
        self.assertTrue(report.degraded)
        self.assertIsNone(report.conflicts[0].winner)

    def test_tie_margin_boundary(self):
        # 差距 0.1 < 0.15 判为平票；0.2 则能裁决
        near = merge_results("t", [res("a", ("k", "x", 1.0)), res("b", ("k", "y", 0.9))])
        self.assertEqual(near.unresolved, ["k"])

        far = merge_results("t", [res("a", ("k", "x", 1.2)), res("b", ("k", "y", 1.0))])
        self.assertEqual(far.facts["k"], "x")

    def test_failed_branch_does_not_vote(self):
        report = merge_results(
            "t",
            [
                res("a", ("k", "x", 1.0)),
                res("b", ("k", "y", 5.0), status=Status.FAILED),
            ],
        )
        self.assertEqual(report.facts["k"], "x")
        self.assertEqual(report.conflicts, [])

    def test_sections_keep_all_statuses(self):
        report = merge_results(
            "t",
            [
                res("a", ("k", "x", 1.0)),
                SubtaskResult(subtask_id="b", status=Status.TIMEOUT, error_code="BUDGET_WALL_TIME"),
            ],
        )
        self.assertEqual([s["subtask_id"] for s in report.sections], ["a", "b"])
        self.assertEqual(report.sections[1]["status"], "timeout")

    def test_empty_results(self):
        report = merge_results("t", [])
        self.assertEqual(report.sections, [])
        self.assertFalse(report.degraded)


class TestMergerWithOrchestrator(unittest.IsolatedAsyncioTestCase):
    async def test_end_to_end_conflict(self):
        from orchestra.agents import FakeAgent
        from orchestra.idempotency import NullResultStore
        from orchestra.models import Subtask, SubtaskKind
        from orchestra.orchestrator import Orchestrator, OrchestratorConfig

        agents = {
            "a": FakeAgent(role="a", latency_s=0, claims={"port": "8080"}),
            "b": FakeAgent(role="b", latency_s=0, claims={"port": "9090"}),
        }
        orch = Orchestrator(agents, NullResultStore(), OrchestratorConfig())
        sts = [
            Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="i1", role="a"),
            Subtask(id="s2", kind=SubtaskKind.RESEARCH, input="i2", role="b"),
        ]
        run = await orch.run("t", sts)
        report = merge_results(run.task_id, run.results)

        self.assertEqual(run.status, Status.OK)  # 分支都成功
        self.assertEqual(report.unresolved, ["port"])  # 但结论打架
        self.assertTrue(report.degraded)



class TestMergerHygiene(unittest.TestCase):
    def test_duplicate_findings_from_same_branch_count_once(self):
        report = merge_results(
            "t",
            [
                res("a", ("k", "x", 0.6), ("k", "x", 0.6), ("k", "x", 0.6)),
                res("b", ("k", "y", 0.9)),
            ],
        )
        # a 重复三条也只算一票 0.6，b 的 0.9 胜出
        self.assertEqual(report.facts["k"], "y")

    def test_nan_confidence_does_not_break_scoring(self):
        report = merge_results(
            "t",
            [res("a", ("k", "x", float("nan"))), res("b", ("k", "y", 0.5))],
        )
        self.assertEqual(report.facts["k"], "y")

    def test_key_whitespace_normalized(self):
        report = merge_results(
            "t",
            [res("a", (" port ", "8080", 1.0)), res("b", ("port", "9090", 1.0))],
        )
        self.assertEqual(report.unresolved, ["port"])

    def test_empty_value_ignored(self):
        report = merge_results(
            "t",
            [res("a", ("k", "", 1.0)), res("b", ("k", "y", 0.5))],
        )
        self.assertEqual(report.facts, {"k": "y"})
        self.assertEqual(report.conflicts, [])

if __name__ == "__main__":
    unittest.main()