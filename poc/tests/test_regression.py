"""回归指标与单 agent 基线的测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.agents import FakeAgent
from orchestra.baseline import SingleAgentRunner
from orchestra.budget import BudgetLimits
from orchestra.merger import merge_results
from orchestra.models import Status, Subtask, SubtaskKind, SubtaskResult, TaskRun
from orchestra.regression import (
    Case,
    CaseMetrics,
    SuiteMetrics,
    Thresholds,
    common_subset,
    compare,
    load_baseline,
    load_cases,
    save_baseline,
    score_case,
)


def run_with(*summaries: str, status: Status = Status.OK) -> TaskRun:
    return TaskRun(
        task_id="t",
        results=[
            SubtaskResult(subtask_id=f"s{i}", status=status, summary=s, tokens=100)
            for i, s in enumerate(summaries)
        ],
        status=status,
        total_tokens=100 * len(summaries),
        wall_ms=200 * len(summaries),
    )


class TestScoring(unittest.TestCase):
    def test_full_coverage(self):
        case = Case(
            id="c1",
            scenario="fanout",
            subtasks=[],
            expect_keywords=["拓扑", "框架"],
        )
        m = score_case(case, run_with("拓扑范式与框架对比"))
        self.assertEqual(m.keyword_coverage, 1.0)
        self.assertTrue(m.ok)

    def test_partial_coverage(self):
        case = Case(id="c1", scenario="fanout", subtasks=[], expect_keywords=["拓扑", "框架"])
        m = score_case(case, run_with("只提到拓扑"))
        self.assertEqual(m.keyword_coverage, 0.5)

    def test_status_mismatch_marks_not_ok(self):
        case = Case(id="c1", scenario="fault", subtasks=[], expect_status="degraded")
        m = score_case(case, run_with("x", status=Status.OK))
        self.assertFalse(m.ok)
        self.assertEqual(m.status, "ok")

    def test_failed_subtasks_counted(self):
        case = Case(id="c1", scenario="fanout", subtasks=[])
        m = score_case(case, run_with("x", status=Status.FAILED))
        self.assertEqual(m.failed_subtasks, 1)


class TestExpectations(unittest.TestCase):
    def test_resumed_shortfall_flagged(self):
        case = Case(id="r", scenario="resume", subtasks=[], min_resumed=2)
        m = score_case(case, run_with("x"))
        self.assertFalse(m.ok)
        self.assertTrue(any("续跑" in n for n in m.notes))

    def test_missing_error_code_flagged(self):
        case = Case(
            id="c", scenario="security", subtasks=[], expect_error_codes=["CREDENTIAL_EXPIRED"]
        )
        m = score_case(case, run_with("x"))
        self.assertFalse(m.ok)
        self.assertTrue(any("CREDENTIAL_EXPIRED" in n for n in m.notes))

    def test_error_code_present_passes(self):
        case = Case(
            id="c",
            scenario="security",
            subtasks=[],
            expect_status="failed",
            expect_error_codes=["SCOPE_DENIED"],
        )
        run = run_with("x", status=Status.FAILED)
        run.results[0].status = Status.FAILED
        run.results[0].error_code = "SCOPE_DENIED"
        m = score_case(case, run)
        self.assertTrue(m.ok, m.notes)


class TestCompare(unittest.TestCase):
    def setUp(self):
        self.case = CaseMetrics("c1", True, "ok", 1.0, 1000, 1000, 0)
        self.base = SuiteMetrics("fanout", [self.case]).to_dict()

    def test_no_regression(self):
        current = SuiteMetrics("fanout", [self.case])
        self.assertEqual(compare(current, self.base), [])

    def test_token_growth_detected(self):
        worse = CaseMetrics("c1", True, "ok", 1.0, 1200, 1000, 0)
        current = SuiteMetrics("fanout", [worse])
        problems = compare(current, self.base)
        self.assertTrue(any("token 成本上涨" in p for p in problems))

    def test_success_drop_detected(self):
        worse = CaseMetrics("c1", False, "failed", 0.5, 900, 900, 1)
        current = SuiteMetrics("fanout", [worse])
        problems = compare(current, self.base)
        self.assertTrue(any("成功率回退" in p for p in problems))

    def test_coverage_drop_detected(self):
        worse = CaseMetrics("c1", True, "ok", 0.7, 1000, 1000, 0)
        current = SuiteMetrics("fanout", [worse])
        problems = compare(current, self.base)
        self.assertTrue(any("覆盖率回退" in p for p in problems))

    def test_custom_thresholds_relax(self):
        worse = CaseMetrics("c1", True, "ok", 1.0, 1200, 1000, 0)
        current = SuiteMetrics("fanout", [worse])
        relaxed = Thresholds(max_token_growth=0.5)
        self.assertEqual(compare(current, self.base, relaxed), [])

    def test_wall_growth_detected(self):
        worse = CaseMetrics("c1", True, "ok", 1.0, 1000, 1500, 0)
        problems = compare(SuiteMetrics("fanout", [worse]), self.base)
        self.assertTrue(any("墙钟上涨" in p for p in problems))


class TestFixtures(unittest.TestCase):
    def test_load_repo_fixtures(self):
        cases = load_cases(ROOT / "fixtures" / "regression.jsonl")
        self.assertGreaterEqual(len(cases), 12)
        ids = {c.id for c in cases}
        self.assertIn("research-3way", ids)
        self.assertIn("bad-input", ids)
        self.assertIn("resume-interrupt", ids)
        self.assertIn("approval-timeout", ids)

    def test_faults_parsed(self):
        cases = {c.id: c for c in load_cases(ROOT / "fixtures" / "regression.jsonl")}
        self.assertEqual(cases["retry-503"].faults["researcher"]["fail_times"], 2)
        self.assertEqual(cases["optional-hang"].limits["seconds"], 1.0)

    def test_common_subset(self):
        a = SuiteMetrics(
            "fanout",
            [
                CaseMetrics("x", True, "ok", 1.0, 100, 10, 0),
                CaseMetrics("y", True, "ok", 1.0, 200, 20, 0),
            ],
        )
        b = SuiteMetrics("single", [CaseMetrics("x", True, "ok", 1.0, 300, 30, 0)])
        fa, fb = common_subset(a, b)
        self.assertEqual([c.case_id for c in fa.cases], ["x"])
        self.assertEqual([c.case_id for c in fb.cases], ["x"])

    def test_baseline_roundtrip(self):
        import tempfile

        m = SuiteMetrics("fanout", [CaseMetrics("c1", True, "ok", 1.0, 10, 20, 0)])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "b.json"
            save_baseline(p, m)
            loaded = load_baseline(p)
        self.assertEqual(loaded["total_tokens"], 10)
        self.assertEqual(loaded["success_rate"], 1.0)

    def test_missing_baseline_returns_none(self):
        self.assertIsNone(load_baseline(ROOT / "fixtures" / "nope.json"))


class TestSingleAgentBaseline(unittest.IsolatedAsyncioTestCase):
    def sts(self, n=3):
        return [
            Subtask(id=f"s{i}", kind=SubtaskKind.RESEARCH, input=f"q{i}")
            for i in range(n)
        ]

    async def test_context_overhead_accumulates(self):
        no_overhead = SingleAgentRunner(FakeAgent(tokens=100, latency_s=0))
        with_overhead = SingleAgentRunner(
            FakeAgent(tokens=100, latency_s=0), context_overhead_tokens=80
        )
        a = await no_overhead.run("t", self.sts(3))
        b = await with_overhead.run("t", self.sts(3))
        self.assertLess(a.total_tokens, b.total_tokens)
        # 串行：墙钟应接近各步之和
        self.assertEqual(len(a.results), 3)

    async def test_hang_marks_timeout(self):
        runner = SingleAgentRunner(
            FakeAgent(hang_s=2.0), limits=BudgetLimits(seconds=0.2, tokens=10_000)
        )
        run = await runner.run("t", self.sts(2))
        self.assertEqual(run.status, Status.FAILED)
        self.assertEqual(run.results[0].status, Status.TIMEOUT)


class TestConflictAndEmptyAssertions(unittest.TestCase):
    """冲突/空结果必须能被断言——否则这两类失败只能靠人眼看报告。"""

    def case(self, **kw) -> Case:
        base = {"id": "c1", "scenario": "fanout", "subtasks": []}
        base.update(kw)
        return Case(**base)

    def mk_run(self, findings_per_branch: list[list[dict]]) -> TaskRun:
        results = [
            SubtaskResult(subtask_id=f"s{i}", status=Status.OK, findings=f, tokens=10)
            for i, f in enumerate(findings_per_branch)
        ]
        return TaskRun(task_id="t", results=results, status=Status.OK)

    def test_missing_conflict_detected(self):
        run = self.mk_run([[{"key": "issue:a.py:1", "value": "有竞争", "confidence": 0.9}]])
        report = merge_results("t", run.results)
        m = score_case(self.case(expect_min_conflicts=1), run, report)
        self.assertFalse(m.ok)
        self.assertTrue(any("冲突数" in n for n in m.notes))

    def test_expected_conflict_satisfied(self):
        run = self.mk_run(
            [
                [{"key": "issue:a.py:1", "value": "端口 8080", "confidence": 0.9}],
                [{"key": "issue:a.py:1", "value": "端口 9090", "confidence": 0.9}],
            ]
        )
        report = merge_results("t", run.results)
        self.assertEqual(len(report.conflicts), 1)
        m = score_case(self.case(expect_min_conflicts=1), run, report)
        self.assertTrue(m.ok)

    def test_empty_expectation_violated_by_fabricated_findings(self):
        run = self.mk_run([[{"key": "issue:a.py:1", "value": "编的", "confidence": 1.0}]])
        report = merge_results("t", run.results)
        m = score_case(self.case(expect_no_findings=True), run, report)
        self.assertFalse(m.ok)
        self.assertTrue(any("零条事实" in n for n in m.notes))

    def test_empty_expectation_satisfied(self):
        run = self.mk_run([[], []])
        report = merge_results("t", run.results)
        m = score_case(self.case(expect_no_findings=True), run, report)
        self.assertTrue(m.ok)


class TestBaselineCommonCases(unittest.TestCase):
    def test_new_cases_do_not_trigger_false_regression(self):
        """新增样本不该被算成成本上涨，否则回退判定会被"加用例"绕过。"""
        old = SuiteMetrics(
            "fanout",
            [
                CaseMetrics("a", True, "ok", 1.0, 100, 100, 0),
                CaseMetrics("b", True, "ok", 1.0, 100, 100, 0),
            ],
        )
        new = SuiteMetrics(
            "fanout",
            [
                CaseMetrics("a", True, "ok", 1.0, 100, 100, 0),
                CaseMetrics("b", True, "ok", 1.0, 100, 100, 0),
                CaseMetrics("c", True, "ok", 1.0, 900, 900, 0),
            ],
        )
        self.assertEqual(compare(new, old.to_dict(), Thresholds()), [])


if __name__ == "__main__":
    unittest.main()