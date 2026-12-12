"""看板指标测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.merger import Conflict, MergedReport
from orchestra.models import Status, SubtaskResult, TaskRun
from orchestra.report import Dashboard, aggregate, percentile, render


def res(sid, status=Status.OK, elapsed=100, tokens=100) -> SubtaskResult:
    return SubtaskResult(
        subtask_id=sid, status=status, summary="s", tokens=tokens, elapsed_ms=elapsed
    )


def run(task_id="t", *results, tokens=None, wall=200, degraded=False) -> TaskRun:
    r = TaskRun(task_id=task_id, results=list(results), wall_ms=wall)
    r.total_tokens = tokens if tokens is not None else sum(x.tokens for x in results)
    r.degraded = degraded
    return r


class TestPercentile(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(percentile([], 50), 0.0)

    def test_single(self):
        self.assertEqual(percentile([42], 95), 42)

    def test_known_values(self):
        vals = [10, 20, 30, 40, 50]
        self.assertEqual(percentile(vals, 50), 30)
        self.assertEqual(percentile(vals, 95), 50)

    def test_p95_of_10(self):
        vals = list(range(1, 11))
        self.assertEqual(percentile(vals, 95), 10)


class TestAggregate(unittest.TestCase):
    def test_counts(self):
        runs = [
            run("t1", res("a"), res("b", Status.FAILED)),
            run("t2", res("c", Status.DEGRADED), res("d"), degraded=True),
        ]
        d = aggregate(runs)
        self.assertEqual(d.runs, 2)
        self.assertEqual(d.subtasks, 4)
        self.assertEqual(d.failed_subtasks, 1)
        self.assertEqual(d.degraded_subtasks, 1)
        self.assertEqual(d.degraded_runs, 1)
        self.assertAlmostEqual(d.failure_rate, 0.25)
        self.assertAlmostEqual(d.degrade_rate, 0.5)

    def test_conflict_rate(self):
        runs = [run("t1", res("a")), run("t2", res("b"))]
        reports = [
            MergedReport(task_id="t1", conflicts=[Conflict(key="k", candidates=[], resolved=True, winner="x")]),
            MergedReport(task_id="t2", conflicts=[]),
        ]
        d = aggregate(runs, reports)
        self.assertEqual(d.conflicts, 1)
        self.assertAlmostEqual(d.conflict_rate, 0.5)
        self.assertEqual(d.unresolved_rate, 0.0)

    def test_unresolved_rate(self):
        reps = [
            MergedReport(
                task_id="t",
                conflicts=[
                    Conflict(key="a", candidates=[], resolved=False),
                    Conflict(key="b", candidates=[], resolved=True, winner="x"),
                ],
            )
        ]
        d = aggregate([run()], reps)
        self.assertAlmostEqual(d.unresolved_rate, 0.5)

    def test_cost_per_run(self):
        d = aggregate([run("t1", tokens=100), run("t2", tokens=300)])
        self.assertEqual(d.avg_tokens_per_run, 200.0)

    def test_wall_percentiles(self):
        d = aggregate([run(f"t{i}", wall=w) for i, w in enumerate([100, 200, 300, 400, 500])])
        data = d.to_dict()["wall_ms"]
        self.assertEqual(data["p50"], 300)
        self.assertEqual(data["p95"], 500)
        self.assertEqual(data["max"], 500)

    def test_skipped_not_counted_as_failure(self):
        d = aggregate([run("t", res("a", Status.SKIPPED))])
        self.assertEqual(d.failed_subtasks, 0)

    def test_empty_dashboard(self):
        d = aggregate([])
        self.assertEqual(d.runs, 0)
        self.assertEqual(d.failure_rate, 0.0)
        self.assertEqual(d.avg_tokens_per_run, 0.0)


class TestRender(unittest.TestCase):
    def test_render_contains_key_numbers(self):
        d = Dashboard(runs=2, subtasks=4, failed_subtasks=1, total_tokens=400)
        d.wall_ms = [100, 300]
        text = render(d)
        self.assertIn("runs=2", text)
        self.assertIn("失败率=25.0%", text)
        self.assertIn("200.0 token", text)


if __name__ == "__main__":
    unittest.main()